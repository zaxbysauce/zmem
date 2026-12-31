"""tests for scripts/host_canary.py — the per-host injection canary (issue #108).

Every test drives the canary as a subprocess with an explicit --data-dir under a
temp dir. The module-level ZMEM_STORE/ZMEM_DATA pins below double as ambient
DECOYS for every child run: the canary must strip them and resolve its own
fixture, which is exactly the AC4 never-touch-the-real-store contract.

Runs standalone: python tests/test_host_canary.py
"""
import atexit
from contextlib import contextmanager
import errno
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CANARY = REPO_ROOT / "scripts" / "host_canary.py"
SESSION_START = REPO_ROOT / "hooks" / "zmem-session-start.sh"

# Issue #351 (A1): the decoy store pins MUST precede the _store_guard import
# below — the guard runs at IMPORT time, so on a developer box with a real
# ~/.zmem store this pins-then-import order is the difference between a green
# bare `python tests/test_host_canary.py` run and a guard abort before any
# test executes (masking every failure). The guard's protection is intact:
# the pins point every store resolution at this scratch decoy, never the
# real store.
_TMP = tempfile.mkdtemp(prefix="zmem-canary-test-")
atexit.register(shutil.rmtree, _TMP, True)
os.environ["ZMEM_STORE"] = os.path.join(_TMP, "decoy-store.sqlite")
os.environ["ZMEM_DATA"] = os.path.join(_TMP, "decoy-data")
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard — AFTER the decoy pins, see A1)
for _v in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "ZMEM_INJECT", "ZMEM_NAMESPACE"):
    os.environ.pop(_v, None)

UUID_RE = re.compile(r"row_id=[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

CANARY_LANES = (
    "hermes-gateway", "hermes-provider-mode", "hermes-compat-mode",
    "claude-compact", "codex-trust", "zcode-duplicate",
    "exec-form-claude", "exec-form-codex", "exec-form-zcode",
)
CANARY_SCHEMA = REPO_ROOT / "scripts" / "canary-schema.json"
CANARY_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "canary"
EXPECTED_LANES = CANARY_FIXTURES / "expected-lanes.json"
sys.path.insert(0, str(REPO_ROOT / "tests" / "support"))
import fake_executor  # noqa: E402 - tests/support seam module


class FakeExecutable:
    """A committed-bytes fake host binary: real file bytes so sha256 is
    calculated, never hard-coded (issue #96 contract)."""

    def __init__(self, name, image, version):
        self.name = name
        self.image = image
        self.version = version
        self.path = Path(tempfile.mkdtemp(prefix="zmem-fakeexe-")) / name
        self.path.write_bytes(image)
        atexit.register(shutil.rmtree, str(self.path.parent), True)

    @classmethod
    def from_fixture(cls, host):
        spec = json.loads(
            (CANARY_FIXTURES / "fake-executables.json")
            .read_text(encoding="utf-8"))[host]
        return cls("fake-%s" % host,
                   spec["image"].encode("utf-8"),
                   spec["version_stdout"].encode("utf-8"))

    def sha256(self):
        import hashlib
        return hashlib.sha256(self.path.read_bytes()).hexdigest()


def load_canary_module():
    """Load scripts/host_canary.py in-process for helper-level unit tests.

    Import is side-effect free (the module only parses args inside main), and
    the decoy env pins above keep any accidental store resolution on the
    fixture, never the real store."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("host_canary_under_test", CANARY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@contextmanager
def _temporary_modules(entries):
    """Restore only the fake modules, preserving imports made by the test."""
    absent = object()
    original = {name: sys.modules.get(name, absent) for name in entries}
    sys.modules.update(entries)
    try:
        yield
    finally:
        for name, value in original.items():
            if value is absent:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


def _embedding_deps_importable() -> bool:
    """The same gate tests/test_model_fallback.py uses (redefined locally so
    this suite never imports that module's env-pinning top level): the ACTIVE
    vector lane is only reachable when onnxruntime/tokenizers/numpy import —
    availability_status() short-circuits to imports_missing otherwise."""
    for mod in ("onnxruntime", "tokenizers", "numpy"):
        try:
            __import__(mod)
        except Exception:
            return False
    return True


LANE_STATUSES = ("ok", "active", "degraded", "error", "not_applicable")


def run_canary(*args, extra_env=None, timeout=600):
    env = dict(os.environ)
    # Issue #432 AC1 (hermeticity): ambient HOME state (real ~/.zmem
    # Tier-0/bg logs) and ambient project-dir markers (wrong-namespace
    # resolution in the driven hooks) make the canary self-test fail
    # standalone on operator boxes (reason=no-row-id) while CI stays
    # green. Sandbox the home and strip the markers; CI is unaffected.
    _home = os.path.join(_TMP, "canary-home")
    os.makedirs(_home, exist_ok=True)
    env["HOME"] = _home
    env["USERPROFILE"] = _home
    env["ZMEM_LAUNCHER_WATCHDOG_MS"] = "60000"
    # Ambient session-identity vars (from the live host session running the
    # suite) make every canary lane share ONE ledger sid: the plain
    # self-test's delivery then dedup-suppresses the compact lane
    # (reason=no-row-id) and the decision line renders the ambient sid
    # instead of the canary's own. Strip them; CI has none.
    for _marker in ("ZMEM_PROJECT", "ZCODE_PROJECT_DIR",
                    "CLAUDE_PROJECT_DIR", "CODEX_PROJECT_DIR",
                    "ZMEM_SESSION", "CLAUDE_SESSION_ID",
                    "ZCODE_SESSION_ID"):
        env.pop(_marker, None)
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(CANARY), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=timeout,
    )


class CanarySelfTestTest(unittest.TestCase):
    def _data_dir(self, name):
        d = Path(tempfile.mkdtemp(prefix="zmem-canary-%s-" % name))
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def test_self_test_pass_all_hosts(self):
        for host in ("claude", "codex", "zcode", "hermes"):
            with self.subTest(host=host):
                d = self._data_dir(host)
                proc = run_canary("--host", host, "--self-test", "--data-dir", str(d))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("verdict=pass", proc.stdout)
                self.assertRegex(proc.stdout, UUID_RE.pattern)
                self.assertRegex(proc.stdout, r"drift=(matched|drifted|unknown)")
                self.assertIn("seeded id=", proc.stdout)
                # Ground the pass in the decision log itself, not just the
                # canary's own verdict line: the seeded row id must appear in
                # the fresh decision line's ids=[...] (closes the
                # fire-and-print-vacuous gap the implementation reviewer
                # flagged). #129: decision lines live in zmem-decisions.log.
                m = re.search(r"row_id=([0-9a-f-]{36})", proc.stdout)
                bg = (d / "zmem-decisions.log").read_text(encoding="utf-8")
                self.assertIn(m.group(1), bg)

    def test_compact_self_test_passes_and_grounded_on_compact_moment(self):
        # Issue #118 (AC2): the compaction lane drives precompact ->
        # postcompact -> session-start(source=compact) through the real
        # launcher and passes only when the query-aware compact branch
        # re-injects the seeded row.
        for host in ("claude", "codex"):
            with self.subTest(host=host):
                d = self._data_dir("compact-" + host)
                proc = run_canary("--host", host, "--compact-self-test",
                                  "--data-dir", str(d))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("mode=compact-self-test", proc.stdout)
                self.assertIn("verdict=pass", proc.stdout)
                bg = (d / "zmem-decisions.log").read_text(encoding="utf-8")
                self.assertIn("moment=session_start_compact", bg)
                # Grounded on the COMPACT moment's line specifically: the
                # precompact drive also writes a decision line and grounding
                # on it would green-light a broken re-injection.
                compact_lines = [l for l in bg.splitlines()
                                 if "moment=session_start_compact" in l]
                self.assertTrue(compact_lines, "no compact-moment decision line")
                m = re.search(r"row_id=([0-9a-f-]{36})", proc.stdout)
                self.assertIn("ids=['%s']" % m.group(1), compact_lines[-1])

    def test_compact_self_test_still_runs_plain_self_test_lane(self):
        # The existing --self-test lane must be untouched by the compact
        # lane's addition (guard against flag cross-wiring).
        d = self._data_dir("plain")
        proc = run_canary("--host", "claude", "--self-test", "--data-dir", str(d))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("mode=self-test", proc.stdout)
        bg = (d / "zmem-decisions.log").read_text(encoding="utf-8")
        self.assertNotIn("moment=session_start_compact", bg)

    def test_decision_line_carries_reason_and_session(self):
        d = self._data_dir("reason")
        proc = run_canary("--host", "claude", "--self-test", "--data-dir", str(d))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        bg = (d / "zmem-decisions.log").read_text(encoding="utf-8")
        self.assertRegex(bg, r"zmem-hook status=\S+ reason=\S+")
        self.assertIn("sid=zmem-canary-selftest", bg)
        # The store the canary reports is the isolated fixture (AC4 invariant).
        # Compare resolved+case-normalized forms: on Windows CI the temp dir
        # arrives as an 8.3 short name (RUNNER~1) while the canary prints the
        # resolved long form (runneradmin) — a raw substring assert
        # false-fails there.
        fixture = os.path.normcase(str((d / "store.sqlite").resolve()))
        self.assertIn(fixture, os.path.normcase(proc.stdout))

    def test_no_seed_fails_no_row_id(self):
        d = self._data_dir("noseed")
        proc = run_canary("--host", "claude", "--self-test", "--no-seed",
                          "--data-dir", str(d))
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("reason=no-row-id", proc.stdout)

    def test_missing_launcher_hook_not_fired(self):
        empty = self._data_dir("emptyroot")
        proc = run_canary("--host", "claude", "--self-test",
                          "--plugin-root", str(empty),
                          "--data-dir", str(self._data_dir("emptyrun")))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("reason=hook-not-fired", proc.stdout)

    def test_broken_hook_path_hook_not_fired(self):
        """AC3: copied tree with zmem-launch.js deleted — the rest intact."""
        broken = self._data_dir("brokenroot")
        shutil.copytree(REPO_ROOT / "hooks", broken / "hooks")
        (broken / "skills" / "memory").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "skills" / "memory" / "scripts",
                        broken / "skills" / "memory" / "scripts")
        (broken / "hooks" / "zmem-launch.js").unlink()
        proc = run_canary("--host", "claude", "--self-test",
                          "--plugin-root", str(broken),
                          "--data-dir", str(self._data_dir("brokenrun")))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("reason=hook-not-fired", proc.stdout)

    def test_skip_when_host_binary_absent(self):
        for host in ("codex", "hermes"):
            with self.subTest(host=host):
                d = self._data_dir("skip-" + host)
                proc = run_canary(
                    "--host", host, "--data-dir", str(d),
                    extra_env={"ZMEM_CANARY_HOST_BIN": os.path.join(_TMP, "absent-bin.exe")},
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("verdict=skip", proc.stdout)
                self.assertIn("reason=host-binary-absent", proc.stdout)

    def test_unsupported_live_session_reason_slug(self):
        """A host with a present binary but no known one-shot session form
        (zcode) must exit 5 with the honest reason slug, not
        hook-not-fired (final-critic finding)."""
        d = self._data_dir("unsupported")
        proc = run_canary(
            "--host", "zcode", "--data-dir", str(d),
            extra_env={"ZMEM_CANARY_HOST_BIN": sys.executable},
        )
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("reason=host-session-unsupported", proc.stdout)

    def test_override_extensionless_path_resolves_via_pathext(self):
        """Windows: an override naming an extension-less path whose .exe
        sibling exists must resolve via PATHEXT (shutil.which cannot — it
        short-circuits dir-bearing names), not report the host binary
        absent (final-critic finding 2, extension-less repro)."""
        if os.name != "nt" or not sys.executable.lower().endswith(".exe"):
            self.skipTest("Windows PATHEXT repro only")
        exe = Path(sys.executable)
        stem = exe.with_suffix("")  # same dir, no extension
        d = self._data_dir("pathext")
        proc = run_canary(
            "--host", "zcode", "--data-dir", str(d),
            extra_env={"ZMEM_CANARY_HOST_BIN": str(stem)},
        )
        # Resolved binary + no session form => exit 5 unsupported. A skip
        # (exit 0, host-binary-absent) would mean PATHEXT probing failed.
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("reason=host-session-unsupported", proc.stdout)

    def test_probe_store_path_beats_ambient_decoys(self):
        d = self._data_dir("probe")
        proc = run_canary(
            "--host", "claude", "--probe-store-path", "--data-dir", str(d),
            extra_env={
                "ZMEM_STORE": os.path.join(_TMP, "decoy-store-2.sqlite"),
                "ZMEM_DATA": os.path.join(_TMP, "decoy-data-2"),
                "CLAUDE_PLUGIN_DATA": os.path.join(_TMP, "decoy-claude"),
                "ZCODE_PLUGIN_DATA": os.path.join(_TMP, "decoy-zcode"),
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("zmem-canary probe store=", proc.stdout)
        fixture = os.path.normcase(str((d / "store.sqlite").resolve()))
        self.assertIn(fixture, os.path.normcase(proc.stdout))
        self.assertNotIn("decoy", proc.stdout)

    def test_leaked_host_detect_vars_cannot_hijack(self):
        """F-002: ambient launcher host-detection vars from a surrounding
        host session must not beat the canary's chosen --host (the launcher's
        detectHost precedence would otherwise drive the wrong host/tree and
        still print verdict=pass)."""
        d = self._data_dir("leak")
        proc = run_canary(
            "--host", "claude", "--self-test", "--data-dir", str(d),
            extra_env={
                "ZMEM_HOST": "codex",
                "PLUGIN_ROOT": _TMP,
                "PLUGIN_DATA": _TMP,
                "CLAUDE_PLUGIN_ROOT": _TMP,
                "ZCODE_PLUGIN_ROOT": _TMP,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("verdict=pass", proc.stdout)
        fixture = os.path.normcase(str((d / "store.sqlite").resolve()))
        self.assertIn(fixture, os.path.normcase(proc.stdout))

    def test_override_directory_skips_not_crashes(self):
        """F-004: a ZMEM_CANARY_HOST_BIN pointing at a directory must follow
        the absent-binary skip contract (exit 0), not crash with an uncaught
        PermissionError/NotADirectoryError from the spawn."""
        d = self._data_dir("diroverride")
        proc = run_canary(
            "--host", "codex", "--data-dir", str(d),
            extra_env={"ZMEM_CANARY_HOST_BIN": _TMP},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("verdict=skip", proc.stdout)
        self.assertIn("reason=host-binary-absent", proc.stdout)

    def test_probe_without_data_dir_probes_default_and_prints_verdict(self):
        """F-007/F-013: --probe-store-path standalone (no --data-dir) must use
        the default temp isolation root instead of crashing with
        TypeError, and probe output must still end in the documented verdict
        line (mode=probe)."""
        proc = run_canary("--host", "claude", "--probe-store-path")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("zmem-canary probe store=", proc.stdout)
        self.assertIn("mode=probe", proc.stdout)
        self.assertIn("verdict=pass", proc.stdout)

    def test_live_host_error_rc_is_attributed(self):
        """F-006: a host binary that spawns but exits non-zero must surface
        its rc + stderr tail for attribution (while the decision line still
        decides the verdict) — not silently swallow both."""
        d = self._data_dir("rcattr")
        proc = run_canary(
            "--host", "codex", "--data-dir", str(d),
            extra_env={"ZMEM_CANARY_HOST_BIN": sys.executable},
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("reason=hook-not-fired", proc.stdout)
        self.assertIn("host session exited rc=", proc.stderr)

    def _codex_tree(self, hooks_value):
        """A copyable plugin tree carrying a codex manifest with a chosen
        hooks value (for the manifest-contract precheck regression)."""
        root = self._data_dir("codex-tree")
        shutil.copytree(REPO_ROOT / "hooks", root / "hooks")
        (root / "skills" / "memory").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "skills" / "memory" / "scripts",
                        root / "skills" / "memory" / "scripts")
        (root / ".codex-plugin").mkdir()
        (root / ".codex-plugin" / "plugin.json").write_text(
            json.dumps({"hooks": hooks_value}), encoding="utf-8")
        return root

    def test_codex_manifest_precheck_blocks_unprefixed(self):
        """F-008: a codex manifest whose hooks path lost the ./ prefix must
        fail the canary (reason=codex-manifest-contract) instead of
        green-lighting hooks codex-cli >= 0.153.0 silently ignores."""
        root = self._codex_tree("hooks/hooks.codex.json")
        proc = run_canary("--host", "codex", "--self-test",
                          "--plugin-root", str(root),
                          "--data-dir", str(self._data_dir("precheck-bad")))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("reason=codex-manifest-contract", proc.stdout)

    def test_codex_manifest_precheck_passes_prefixed(self):
        """F-008 control: a compliant ./ manifest drives the full self-test
        to verdict=pass — proving the precheck consults the manifest without
        breaking legitimate codex runs."""
        root = self._codex_tree("./hooks/hooks.codex.json")
        proc = run_canary("--host", "codex", "--self-test",
                          "--plugin-root", str(root),
                          "--data-dir", str(self._data_dir("precheck-ok")))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("verdict=pass", proc.stdout)

    def test_result_schema_requires_sha_version_and_hook_ids(self):
        """Issue #96 AC1: the strict result contract — exact key set,
        enum/nullability rules, conditional Hermes callback evidence, and the
        ``<event>:<command-basename>`` id rule, all enforced by the
        standard-library validator against scripts/canary-schema.json and the
        generated expected-lanes contract fixture."""
        mod = load_canary_module()
        schema = json.loads(CANARY_SCHEMA.read_text(encoding="utf-8"))
        self.assertTrue(EXPECTED_LANES.is_file(),
                        "expected-lanes.json must be generated and committed")
        expected = json.loads(EXPECTED_LANES.read_text(encoding="utf-8"))
        self.assertEqual(sorted(expected["lanes"]), sorted(CANARY_LANES))
        empty = {"path": "seed", "kind": "directory"}
        inventories = {name: {"before": [dict(empty)], "after": [dict(empty)]}
                       for name in schema["inventory_roots"]}

        def golden(**over):
            base = mod.build_result(
                "exec-form-zcode", "zcode", "fail", "version-unavailable",
                sha="a" * 64, version=None, command=["node"],
                inventories=json.loads(json.dumps(inventories)),
                manifest_hook_ids=["SessionStart:zmem-launch.js"],
                fired_hook_ids=[])
            base.update(over)
            return base

        # The golden result validates clean.
        with unittest.mock.patch.object(mod, "CANARY_SCHEMA_PATH",
                                        CANARY_SCHEMA):
            self.assertEqual(mod._validate_result_object(golden(), schema),
                             [])
            # Extra keys are rejected (mode alone is optional; a truly
            # unknown key is not).
            extra = golden()
            extra["surprise"] = "unexpected"
            problems = mod._validate_result_object(extra, schema)
            self.assertTrue(any("unexpected key" in p for p in problems),
                             problems)
            # Fixed nullability: a skip with a measured sha is invalid.
            skip = golden(verdict="skip", reason="executable-absent")
            problems = mod._validate_result_object(skip, schema)
            self.assertTrue(any("skip requires" in p for p in problems),
                             problems)
            # version-unavailable must carry version null.
            vu = golden(version="fake-zcode 96.1")
            problems = mod._validate_result_object(vu, schema)
            self.assertTrue(any("version-unavailable" in p for p in problems),
                             problems)
            # Conditional Hermes callback evidence: a hermes pass without it
            # is invalid; with it, valid.
            hermes = golden(lane="hermes-provider-mode", host="hermes",
                            verdict="pass", reason="hermes-delivery-verified",
                            mode="provider")
            problems = mod._validate_result_object(hermes, schema)
            self.assertTrue(any("callback_evidence" in p for p in problems),
                             problems)
            hermes["callback_evidence"] = ["pre_llm_call"]
            self.assertEqual(mod._validate_result_object(hermes, schema), [])
            # The <event>:<command-basename> id rule.
            badid = golden(manifest_hook_ids=["SessionStart"])
            problems = mod._validate_result_object(badid, schema)
            self.assertTrue(any("hook-id" in p for p in problems), problems)
            # manifest_hook_ids must be non-empty outside hermes lanes.
            noids = golden(manifest_hook_ids=[])
            problems = mod._validate_result_object(noids, schema)
            self.assertTrue(any("manifest_hook_ids must not be empty" in p
                                for p in problems), problems)
            # claude-compact requires compact_result in the enum.
            cc = golden(lane="claude-compact", host="claude",
                        verdict="fail", reason="compact-undetermined")
            problems = mod._validate_result_object(cc, schema)
            self.assertTrue(any("compact_result" in p for p in problems),
                            problems)
            cc["compact_result"] = "unknown"
            self.assertEqual(mod._validate_result_object(cc, schema), [])
            # zcode-duplicate requires one_copy with valid values.
            zd = golden(lane="zcode-duplicate", host="zcode",
                        verdict="fail", reason="duplicate-install")
            problems = mod._validate_result_object(zd, schema)
            self.assertTrue(any("one_copy" in p for p in problems), problems)
            zd["one_copy"] = {"verdict": "banana", "reason": "x"}
            problems = mod._validate_result_object(zd, schema)
            self.assertTrue(any("one_copy verdict/reason" in p
                                for p in problems), problems)
            zd["one_copy"] = {"verdict": "pass",
                              "reason": "single-copy-pass"}
            self.assertEqual(mod._validate_result_object(zd, schema), [])
            # Timestamp is end-anchored (malformed suffixes rejected).
            ts = golden()
            ts["timestamp"] = "2026-09-10T00:00:00Zextra"
            problems = mod._validate_result_object(ts, schema)
            self.assertTrue(any("timestamp" in p for p in problems),
                            problems)
            # Symlink targets must be POSIX-relative.
            esc = golden()
            esc["inventories"] = json.loads(json.dumps(inventories))
            esc["inventories"]["host-roots"]["after"] = [
                {"path": "escaped", "kind": "symlink",
                 "target": "../../etc/passwd"}]
            problems = mod._validate_result_object(esc, schema)
            self.assertTrue(any("POSIX-relative" in p for p in problems),
                            problems)
            # canary-data changes outside the schema allowlist are rejected.
            rogue = golden()
            rogue["inventories"] = json.loads(json.dumps(inventories))
            rogue["inventories"]["canary-data"]["after"] = [
                {"path": "zzz-rogue.bin", "kind": "file", "size": 1,
                 "sha256": "c" * 64}]
            problems = mod._validate_result_object(rogue, schema)
            self.assertTrue(any("outside the allowed set" in p
                                for p in problems), problems)
            # Issue #131 (PR #306 review gap): the lanes health object
            # branch. A correct five-lane object built from the schema's
            # own enums.lane_names validates clean...
            good_lanes = {name: {"status": "ok", "reason": None}
                          for name in schema["enums"]["lane_names"]}
            self.assertEqual(
                mod._validate_result_object(golden(lanes=good_lanes), schema),
                [], "a well-formed lanes object must validate clean")
            # ...a wrong lane NAME set does not (one renamed lane).
            bad_names = dict(good_lanes)
            del bad_names["fts"]
            bad_names["fulltext"] = {"status": "ok", "reason": None}
            problems = mod._validate_result_object(
                golden(lanes=bad_names), schema)
            self.assertTrue(any("exactly the five lane names" in p
                                for p in problems), problems)
            # ...a bogus status value does not (outside lane_status).
            bad_status = dict(good_lanes)
            bad_status["vector"] = {"status": "healthy", "reason": None}
            problems = mod._validate_result_object(
                golden(lanes=bad_status), schema)
            self.assertTrue(any("lanes.vector.status" in p
                                for p in problems), problems)
            # ...a non-string, non-null reason does not.
            bad_reason = dict(good_lanes)
            bad_reason["fts"] = {"status": "ok", "reason": 42}
            problems = mod._validate_result_object(
                golden(lanes=bad_reason), schema)
            self.assertTrue(any("lanes.fts.reason must be a string or null"
                                in p for p in problems), problems)
            # ...and an explicit "lanes": null does not slip through as if
            # the key were absent.
            problems = mod._validate_result_object(golden(lanes=None), schema)
            self.assertTrue(any("exactly the five lane names" in p
                                for p in problems), problems)

    # ------------------------------------------------------------------
    # Issue #131: the lane-health JSON line printed after the verdict line.
    # ------------------------------------------------------------------

    @staticmethod
    def _lanes_from_stdout(stdout: str) -> dict:
        """Extract the single JSON lanes object from a self-test stdout."""
        json_objs = []
        for line in stdout.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                json_objs.append(obj)
        if len(json_objs) != 1:
            raise AssertionError(
                "expected exactly one dict-shaped JSON stdout line, got %d: %r"
                % (len(json_objs), stdout))
        lanes = json_objs[0].get("lanes")
        assert isinstance(lanes, dict), lanes
        return lanes

    def test_json_verdict_contains_lane_health(self):
        """#131: the self-test keeps its byte-identical verdict line AND
        appends exactly ONE JSON stdout line carrying the five-lane health
        object (fts/vector/entity/graph/temporal), every lane status drawn
        from the schema's lane_status vocabulary."""
        d = self._data_dir("lanes")
        proc = run_canary("--host", "claude", "--self-test", "--data-dir", str(d))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # The verdict line is byte-shape unchanged (parsers anchor on it).
        self.assertRegex(proc.stdout,
                         r"zmem-canary host=claude mode=self-test verdict=pass")
        lanes = self._lanes_from_stdout(proc.stdout)
        self.assertEqual(sorted(lanes),
                         ["entity", "fts", "graph", "temporal", "vector"])
        for name, lane in lanes.items():
            with self.subTest(lane=name):
                self.assertIn(lane["status"], LANE_STATUSES, lane)

    def test_vector_lane_degraded_without_model(self):
        """#131: with no model under the canary's own isolated models dir,
        every host's self-test still exits 0 and reports the vector lane as
        degraded with a non-empty reason slug (model_file_missing when the
        embedding deps import; imports_missing in a bare CI interpreter)."""
        for host in ("claude", "codex", "zcode", "hermes"):
            with self.subTest(host=host):
                d = self._data_dir("nodeg-" + host)
                proc = run_canary("--host", host, "--self-test",
                                  "--data-dir", str(d))
                self.assertEqual(proc.returncode, 0,
                                 proc.stdout + proc.stderr)
                lanes = self._lanes_from_stdout(proc.stdout)
                vector = lanes["vector"]
                self.assertEqual(vector["status"], "degraded", vector)
                self.assertTrue(
                    isinstance(vector["reason"], str) and vector["reason"],
                    "the degraded vector lane must name a reason: %r" % vector)

    @unittest.skipUnless(
        _embedding_deps_importable(),
        "the ACTIVE vector lane needs importable onnxruntime/tokenizers/"
        "numpy — lane_health applies the deep-checksum verdict, so the "
        "model bytes must be checksum-pinned (the test patches the digest "
        "to its seeded fixture bytes) before the lane can read active")
    def test_vector_lane_active_with_verified_model(self):
        """#131: after a self-test run creates the canary store, place a
        checksum-pinned model pair under <data_dir>/models, seed the
        watermark (embedded_at + meta last_successful_index) directly, and
        probe lane_health IN-PROCESS: the vector lane reports active with
        the exact payload pinned by tests/fixtures/embedding_health/
        expected-active.json (digest-pinned; models_dir excluded because
        the runtime resolves it)."""
        import hashlib
        import sqlite3

        d = self._data_dir("active")
        store = d / "store.sqlite"
        proc = run_canary("--host", "claude", "--self-test", "--data-dir", str(d))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(store.is_file(), "self-test must have created the store")

        # lane_health runs at the END of the self-test, so the model pair and
        # the watermark can only be seeded AFTER the run — probe in-process.
        models = d / "models"
        models.mkdir(exist_ok=True)
        (models / "minilm.onnx").write_bytes(b"fixture-active-model-bytes")
        (models / "tokenizer.json").write_bytes(b"{}")
        conn = sqlite3.connect(str(store))
        try:
            conn.execute(
                "UPDATE memory SET embedded_at='2026-09-10T00:00:00Z', "
                "embedding=X'0000000000' WHERE superseded_at IS NULL")
            conn.execute(
                "INSERT INTO meta VALUES('last_successful_index',"
                "'2026-09-10T00:00:00Z')")
            conn.commit()
        finally:
            conn.close()

        mod = load_canary_module()
        # lane_health applies the memoized deep-checksum verdict (the same
        # probe doctor uses), so synthetic model bytes that do NOT match the
        # pinned digest are correctly reported as model_checksum_mismatch.
        # Pin the expected hash to the seeded bytes for the duration of the
        # probe so the "active" lane under test is reachable at all — an
        # unpatched run asserts `active` against a model the lane correctly
        # refuses, which is green only on a CI box with no runtime installed.
        embeddings_mod = sys.modules.get("embeddings")
        if embeddings_mod is None:
            import importlib
            sys.path.insert(0, str(REPO_ROOT / "skills" / "memory" / "scripts"))
            embeddings_mod = importlib.import_module("embeddings")
        seeded_sha = hashlib.sha256(
            (models / "minilm.onnx").read_bytes()).hexdigest()
        seeded_tok_sha = hashlib.sha256(
            (models / "tokenizer.json").read_bytes()).hexdigest()
        pinned = embeddings_mod._MODEL_SHA256
        embeddings_mod._MODEL_SHA256 = seeded_sha
        # #418: the lane probe ALSO digest-checks tokenizer.json against
        # embed_profiles.TOKENIZER_SHA256 — pin that to the seeded b"{}"
        # bytes the same way for the duration of the probe.
        import embed_profiles as _canary_ep
        pinned_tok = _canary_ep.TOKENIZER_SHA256
        _canary_ep.TOKENIZER_SHA256 = seeded_tok_sha
        # verify_checksum_cached memoizes POSITIVE verdicts on (mtime, size);
        # a matching verdict for these exact bytes was never cached before, so
        # the probe hashes them fresh against the patched pin.
        try:
            lanes = mod.lane_health(str(d), str(store))
        finally:
            embeddings_mod._MODEL_SHA256 = pinned
            _canary_ep.TOKENIZER_SHA256 = pinned_tok
        vector = lanes["vector"]
        self.assertEqual(vector["status"], "active", lanes)

        fixture = (REPO_ROOT / "tests" / "fixtures" / "embedding_health"
                   / "expected-active.json")
        raw = fixture.read_bytes()
        self.assertEqual(
            hashlib.sha256(raw).hexdigest(),
            "04f0465bd0c7a01e0f1807785dec0348216bb23bc497e3579e7eb0592c9bcc61",
            "expected-active.json drifted — regenerate via "
            "tests/fixtures/embedding_health/build_fixtures.py and update "
            "the pinned digest deliberately")
        expected = json.loads(raw)
        # Field-by-field against the frozen fixture (models_dir excluded:
        # the runtime command resolves it; the fixture pins the literal
        # `fixture-models` sentinel for that one field).
        self.assertEqual(expected["vector_status"], "active")
        self.assertIsNone(expected["reason"])
        self.assertEqual(
            vector,
            {
                "status": expected["vector_status"],
                "reason": expected["reason"],
                "last_successful_embed": expected["last_successful_embed"],
                "last_successful_index": expected["last_successful_index"],
                "unembedded_backlog": expected["unembedded_backlog"],
            },
        )


class CanaryHelperUnitTest(unittest.TestCase):
    """Helper-level tests (in-process module load) for assertion logic that
    subprocess e2e runs cannot reach deterministically."""

    def _load(self):
        return load_canary_module()

    def _data_dir(self, name):
        d = Path(tempfile.mkdtemp(prefix="zmem-canary-%s-" % name))
        self.addCleanup(shutil.rmtree, d, True)
        return d

    @staticmethod
    def _fake_runner(children_stdout=b"{}\n", version_stdout=b"", rc=0,
                     on_launch=None):
        """A hermetic CommandRunner for the lane tests: manifest children
        (zmem-launch.js argv) get children_stdout; host version invocations
        get version_stdout. on_launch observes every argv."""
        def _run(argv, *, input_bytes, env, cwd, deadline_s, deadline=None):
            if on_launch is not None:
                on_launch([str(a) for a in argv])
            joined = " ".join(str(a) for a in argv)
            out = (children_stdout if "zmem-launch.js" in joined
                   else version_stdout)
            return subprocess.CompletedProcess([str(a) for a in argv], rc,
                                               out, b"")
        return _run

    def test_claude_codex_zcode_exec_forms(self):
        """Issue #96 AC2/AC5: the exec-form lanes with FakeExecutable +
        FakeExecutor — every manifest-derived event id and exact child stdout
        bytes, the Codex structural trust state, and the two-root/one-root
        ZCode outcomes."""
        mod = self._load()
        # -- exec-form-claude: manifest children emit the translated object;
        #    the documented live-session surface emits the fake's version.
        fake = FakeExecutable.from_fixture("claude")
        seen = []

        def resolve(name):
            return str(fake.path) if name == "claude" else None

        result = mod.run_exec_form_lane(
            "claude", REPO_ROOT, self._data_dir("exec-claude"), None,
            resolve_executable=resolve,
            command_runner=self._fake_runner(
                children_stdout=b"{}\n",
                version_stdout=fake.version,
                on_launch=seen.append))
        self.assertEqual(result["verdict"], "pass", result["notes"])
        self.assertEqual(result["version"], "fake-claude 96.1")
        self.assertEqual(result["sha"], fake.sha256())
        manifest_ids = mod.derive_hook_ids("claude", REPO_ROOT)
        self.assertTrue(manifest_ids)
        self.assertEqual(result["manifest_hook_ids"], sorted(manifest_ids))
        for hid in manifest_ids:
            self.assertIn(hid, result["fired_hook_ids"])
        launches = [argv for argv in seen if "zmem-launch.js"
                    in " ".join(argv)]
        self.assertTrue(launches)
        for argv in launches:
            self.assertTrue(
                any(p.replace("\\", "/").endswith("hooks/zmem-launch.js")
                    for p in argv),
                "launcher path not substituted from the manifest: %r" % argv)
        # -- exec-form-zcode (no documented version surface): children pass
        #    but the lane records the schema-defined version-unavailable.
        fake_z = FakeExecutable.from_fixture("zcode")
        result = mod.run_exec_form_lane(
            "zcode", REPO_ROOT, self._data_dir("exec-zcode"), None,
            resolve_executable=lambda name: str(fake_z.path)
            if name == "zcode" else None,
            command_runner=self._fake_runner(children_stdout=b"{}\n"))
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["reason"], "version-unavailable")
        self.assertIsNone(result["version"])
        self.assertIsNotNone(result["sha"])
        # -- codex-trust: the fake codex executable emits the deterministic
        #    version token; the isolated hooks.state is operator-side consent
        #    state and is written BEFORE the lane runs (a state appearing
        #    mid-run is exactly what the inventory proof must flag).
        fake_cx = FakeExecutable.from_fixture("codex")

        def codex_runner():
            def _run(argv, *, input_bytes, env, cwd, deadline_s,
                     deadline=None):
                argv = [str(a) for a in argv]
                joined = " ".join(argv)
                if "exec" in joined and "--skip-git-repo-check" in joined:
                    return subprocess.CompletedProcess(argv, 0,
                                                       fake_cx.version, b"")
                return subprocess.CompletedProcess(argv, 0, b"{}\n", b"")
            return _run

        def write_state(data_dir, state_events):
            state_dir = Path(data_dir) / "operator-config" / "codex"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "hooks.state").write_text(
                json.dumps({"hooks": state_events}), encoding="utf-8")

        # A state carrying every manifest event => trusted.
        events = {event: {"trusted": True}
                  for event in mod._manifest_events(REPO_ROOT, "codex")}
        ok_dir = self._data_dir("codex-trust-ok")
        write_state(ok_dir, events)
        result = mod.run_codex_trust_lane(
            REPO_ROOT, ok_dir, None,
            codex_executable=str(fake_cx.path),
            command_runner=codex_runner())
        self.assertEqual(result["verdict"], "pass", result["notes"])
        self.assertEqual(result["fired_hook_ids"], [])
        self.assertEqual(result["version"], "fake-codex 96.1")
        # An absent state => untrusted-hook with derived missing ids.
        result = mod.run_codex_trust_lane(
            REPO_ROOT, self._data_dir("codex-trust-missing"), None,
            codex_executable=str(fake_cx.path),
            command_runner=codex_runner())
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["reason"], "untrusted-hook")
        self.assertEqual(sorted(result["fired_hook_ids"]),
                         sorted(mod.derive_hook_ids("codex", REPO_ROOT)))
        # -- zcode-duplicate: the injected runner appends a decision line per
        #    launcher drive; both roots firing is the duplicate condition and
        #    the one-root re-fire is the single-copy pass.
        def zdup_runner(fire):
            def _run(argv, *, input_bytes, env, cwd, deadline_s,
                     deadline=None):
                joined = " ".join(str(a) for a in argv)
                if "zmem-launch.js" in joined and fire:
                    log = Path(env["ZMEM_DATA"]) / "zmem-decisions.log"
                    with log.open("a", encoding="utf-8") as fh:
                        fh.write("[1700000000] zmem-hook status=injected "
                                 "reason=injected ids=['x'] all=['x'] "
                                 "sid=s\n")
                    return subprocess.CompletedProcess(
                        [str(a) for a in argv], 0, b"{}\n", b"")
                return subprocess.CompletedProcess(
                    [str(a) for a in argv], 0, b"96.1\n", b"")
            return _run

        result = mod.run_zcode_duplicate_lane(
            REPO_ROOT, self._data_dir("zdup"), None,
            command_runner=zdup_runner(True))
        self.assertEqual(result["verdict"], "fail", result["notes"])
        self.assertEqual(result["reason"], "duplicate-install")
        self.assertEqual(result["one_copy"]["reason"], "single-copy-pass")
        self.assertEqual(result["one_copy"]["verdict"], "pass")
        # Only one root firing => no duplicate condition.
        result = mod.run_zcode_duplicate_lane(
            REPO_ROOT, self._data_dir("zdup-one"), None,
            command_runner=zdup_runner(False))
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["reason"], "single-copy-pass")

    def test_fake_executor_deadline_cancels_without_late_write(self):
        """Issue #96 seam contract: the injected FakeExecutor implements the
        Scheduler surface (submit/advance/now) and the DeadlineExecutor
        surface — at the deadline run_command returns None, the child call is
        cancelled exactly once, cancelling the wrapper KILLS the real child
        (delegated _ChildCall.cancel), and a cancelled call can never write
        late (invoking it raises Cancelled)."""
        mod = self._load()

        # DeadlineExecutor surface: the first run hits its deadline; the
        # wrapped _ChildCall.cancel must fire, killing the real child.
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        self.addCleanup(lambda: (child.kill(), child.wait(timeout=5)))
        executor = fake_executor.FakeExecutor(deadline_hits={1})
        out = mod.run_command(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            input_bytes=None, env=os.environ.copy(), cwd=".",
            deadline_s=30, deadline=executor)
        self.assertIsNone(out, "a deadline-hit child must yield None")
        self.assertEqual(len(executor.cancellations), 1)
        # The delegation proof: a real child handed through the SAME wrap
        # path is dead after cancel — not an orphan sleeping on.
        call = mod._ChildCall(child)
        wrapped = fake_executor.FakeCall(call)
        wrapped.cancel()
        self.assertTrue(wrapped.cancelled)
        rc = child.wait(timeout=5)
        self.assertNotEqual(rc, 0, "the cancelled child must be killed")

        # No-late-write: a cancelled FakeCall can never run again.
        with self.assertRaises(fake_executor.FakeCall.Cancelled):
            wrapped()

        # Scheduler surface: submit/advance/now drive deterministic firing.
        executor = fake_executor.FakeExecutor()
        fired = []
        executor.submit(lambda: fired.append("tick"), delay_s=5)
        executor.advance(3)
        self.assertEqual(executor.now(), 3)
        self.assertEqual(fired, [], "nothing fires before its delay")
        executor.advance(2)
        self.assertEqual(fired, ["tick"], "work fires exactly at the delay")

    def test_pinned_sha_and_lane_names(self):
        """Issue #96: the pinned Hermes sha default, the nine lane choices,
        Hermes version measurement, and the argparse exit-2 usage rules."""
        mod = self._load()
        hermes = json.loads(
            (CANARY_FIXTURES / "hermes" / "cdf4c76.json")
            .read_text(encoding="utf-8"))
        self.assertEqual(hermes["sha"], "cdf4c76")
        self.assertEqual(hermes["version"], "0.21.1")
        self.assertEqual(sorted(mod.LANE_HOSTS), sorted(CANARY_LANES))
        self.assertEqual(len(mod.LANE_HOSTS), 9)
        # Exit 2: a Hermes lane without --hermes-root.
        with self.assertRaises(SystemExit) as ctx:
            mod.main(["--host", "hermes", "--lane", "hermes-gateway"])
        self.assertEqual(ctx.exception.code, 2)
        # Exit 2: an incompatible host/lane pair.
        with self.assertRaises(SystemExit) as ctx:
            mod.main(["--host", "claude", "--lane", "hermes-gateway",
                      "--hermes-root", str(REPO_ROOT)])
        self.assertEqual(ctx.exception.code, 2)
        # Exit 2: --result-json without --lane.
        with self.assertRaises(SystemExit) as ctx:
            mod.main(["--host", "claude",
                      "--result-json", "x.json"])
        self.assertEqual(ctx.exception.code, 2)
        # Hermes version measurement: a fake hermes root whose --version
        # output and git HEAD both measure; a sha mismatch is a structured
        # fail carrying the MEASURED version.
        fake_hermes = FakeExecutable("hermes", b"#!/bin/sh\n",
                                     b"Hermes 0.21.1\n")
        root = fake_hermes.path.parent

        def hermes_runner(measured_head, version_stdout):
            def _run(argv, *, input_bytes, env, cwd, deadline_s,
                     deadline=None):
                argv = [str(a) for a in argv]
                if argv[-1] == "--version":
                    return subprocess.CompletedProcess(argv, 0,
                                                       version_stdout, b"")
                if "rev-parse" in argv:
                    return subprocess.CompletedProcess(argv, 0,
                                                       measured_head, b"")
                return subprocess.CompletedProcess(argv, 0, b"{}\n", b"")
            return _run

        result = mod.run_hermes_lane(
            "hermes-gateway", root, self._data_dir("hermes-sha"), "cdf4c76",
            None, command_runner=hermes_runner("cdf4c76" + "0" * 32,
                                               fake_hermes.version))
        self.assertNotEqual(result["verdict"], "skip")
        self.assertEqual(result["hermes_version_measured"], "Hermes 0.21.1")
        result = mod.run_hermes_lane(
            "hermes-gateway", root, self._data_dir("hermes-sha-bad"),
            "cdf4c76",
            None, command_runner=hermes_runner("deadbeef" + "0" * 32,
                                               fake_hermes.version))
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["reason"], "sha-mismatch")
        self.assertEqual(result["hermes_version_measured"], "Hermes 0.21.1")

    def test_provider_and_compatibility_are_distinct(self):
        """Issue #96: the isolated provider config carries memory.provider:
        zmem, the compatibility config carries the pre_llm_call shell hook +
        hooks_auto_accept, the chat argv are the supported forms, and the
        bare-fence / <memory-context> wrapper boundary holds."""
        mod = self._load()
        fake_hermes = FakeExecutable("hermes", b"#!/bin/sh\n",
                                     b"Hermes 0.21.1\n")
        root = fake_hermes.path.parent
        head = "cdf4c76" + "0" * 32

        def hermes_runner(argv, *, input_bytes, env, cwd, deadline_s,
                          deadline=None):
            argv = [str(a) for a in argv]
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0,
                                                   fake_hermes.version, b"")
            if "rev-parse" in argv:
                return subprocess.CompletedProcess(argv, 0, head, b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        data_dir = self._data_dir("hermes-modes")
        provider = mod.run_hermes_lane(
            "hermes-provider-mode", root, data_dir / "prov", "cdf4c76", None,
            command_runner=hermes_runner)
        compat = mod.run_hermes_lane(
            "hermes-compat-mode", root, data_dir / "compat", "cdf4c76", None,
            command_runner=hermes_runner)
        prov_cfg = (data_dir / "prov" / "hermes-home" / "config.yaml"
                    ).read_text(encoding="utf-8")
        compat_cfg = (data_dir / "compat" / "hermes-home" / "config.yaml"
                      ).read_text(encoding="utf-8")
        self.assertIn("memory:\n  provider: zmem\n", prov_cfg)
        self.assertNotIn("hooks_auto_accept", prov_cfg)
        self.assertNotIn("provider: zmem", compat_cfg)
        self.assertIn("pre_llm_call:", compat_cfg)
        self.assertIn("zmem-hermes-reflect.py", compat_cfg)
        self.assertIn("hooks_auto_accept: true", compat_cfg)
        self.assertEqual(provider["mode"], "provider")
        self.assertEqual(compat["mode"], "compatibility")
        self.assertIn("canary provider prompt", " ".join(provider["command"]))
        self.assertIn("canary compatibility prompt", " ".join(compat["command"]))
        for lane_result in (provider, compat):
            self.assertEqual(lane_result["callback_evidence"],
                             ["pre_llm_call"])
        # Verdict assertions: with the fake runner the chat runs cleanly but
        # no isolated-store delivery evidence exists, so both lanes are the
        # deterministic structured fail — not just "any verdict passes".
        self.assertEqual(provider["verdict"], "fail",
                         provider["notes"])
        self.assertEqual(provider["reason"], "hermes-delivery-unverified")
        self.assertEqual(compat["verdict"], "fail", compat["notes"])
        self.assertEqual(compat["reason"], "hermes-delivery-unverified")
        # The bare-fence boundary: the store-rendered fence itself never
        # carries the Hermes wrapper — wrapping is Hermes' own act.
        fence = ("<<<ZMEM_UNTRUSTED_FENCE>>>\n"
                 "# canary\n"
                 "<<<END_ZMEM_UNTRUSTED_FENCE>>>\n")
        self.assertNotIn("<memory-context>", fence)
        self.assertIn("<memory-context>",
                      "<memory-context>\n%s\n</memory-context>" % fence)

    def test_store_open_timing_does_not_count_as_hermes_delivery(self):
        mod = self._load()
        data_dir = self._data_dir("hermes-timing-only")
        ops = data_dir / "ops"
        ops.mkdir(parents=True)
        decisions = data_dir / "zmem-decisions.log"
        for name in ("store-open.jsonl", "store-open.jsonl.1", ".store-open.lock",
                     ".store-open.lock.release.test"):
            (ops / name).touch()

        self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0, set(),
                                                seeded_row="m1"))
        self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0,
                                                seeded_row="m1"))
        segment = ops / ("%s.ledger.seg.%s" % ("a" * 32, "b" * 32))
        segment.write_text('{"id": "m1", "moment": "session_start"}\n',
                           encoding="utf-8")
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, 0, set(),
                                               seeded_row="m1"))
        self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0, {segment.name},
                                                seeded_row="m1"))
        decisions.write_text(
            "[1] zmem-hook status=injected reason=ok ids=['m1'] all=['m1']\n",
            encoding="utf-8")
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, 0, {segment.name},
                                               seeded_row="m1"))

    def test_content_that_is_not_a_delivery_row_is_not_delivery(self):
        # Implementation review IR-3: a fresh ledger-shaped file with content
        # that is not a delivered-memory row must not be delivery evidence.
        mod = self._load()
        data_dir = self._data_dir("hermes-not-rows")
        ops = data_dir / "ops"
        ops.mkdir(parents=True)
        decisions = data_dir / "zmem-decisions.log"
        stem = "a" * 32
        for name, body, expected in (
                ("%s.ledger.seg.%s" % (stem, "b" * 32), "not-json\n", False),
                ("%s.ledger.seg.%s" % (stem, "c" * 32), '{"id": "m1"}\nbroken\n', False),
                ("%s.ledger.seg.%s" % (stem, "d" * 32), '"a bare string"\n', False),
                ("%s.ledger.seg.%s" % (stem, "e" * 32), '{"id": "m1"}\r\n', True),
                # Implementation review IR-4: an object that parses is not
                # yet a delivery entry. The writer's own rule is a non-empty
                # string id.
                ("%s.ledger.seg.%s" % (stem, "0" * 32), "{}\n", False),
                ("%s.ledger.seg.%s" % (stem, "1" * 32), '{"moment": "x", "ts": 1}\n', False),
                ("%s.ledger.seg.%s" % (stem, "2" * 32), '{"id": ""}\n', False),
                ("%s.ledger.seg.%s" % (stem, "3" * 32), '{"id": 7}\n', False),
                ("%s.ledger.seg.%s" % (stem, "4" * 32),
                 '{"id": "m1", "moment": "session_start", "ts": 1, "text": "x"}\n', True),
                ("%s.ledger" % stem, '{"entries": ["not an object"]}', False),
                ("%s.ledger" % ("f" * 32), '{"entries": [{}], "extra": 1}', False),
                ("%s.ledger" % ("9" * 32), '{"entries": [{"ts": 1, "text": "x"}]}', False),
                ("%s.ledger" % ("8" * 32), '{"entries": [{"id": "m1"}, {}]}', False),
                ("%s.ledger" % ("7" * 32), '{"entries": [{"id": "m1"}], "extra": 1}', True),
        ):
            path = ops / name
            path.write_bytes(body.encode("utf-8"))
            with self.subTest(name=name[-6:]):
                # An empty baseline: the file is new, so freshness alone
                # must not carry it.
                self.assertEqual(mod._holds_delivery(path, "m1"), expected)
                self.assertEqual(
                    mod._delivery_evidence(data_dir, decisions, 0, {},
                                           seeded_row="m1"), expected)
                path.unlink()

    def test_hermes_gateway_probe_stops_its_harness_on_every_early_return(self):
        # Plan-critic PC-5, carried to the implementation review: each early
        # return of the gateway probe releases the gateway process it started.
        mod = self._load()
        fake_hermes = FakeExecutable("hermes", b"#!/bin/sh\n", b"Hermes 0.21.1\n")
        root = fake_hermes.path.parent
        head = "cdf4c76" + "0" * 32
        probes = []

        def runner(argv, *, input_bytes, env, cwd, deadline_s, deadline=None):
            argv = [str(a) for a in argv]
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0, fake_hermes.version, b"")
            if "rev-parse" in argv:
                return subprocess.CompletedProcess(argv, 0, head, b"")
            probes.append(argv)
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        class Harness:
            def __init__(self, start=True, inject=None):
                self.starts, self.stops = 0, 0
                self._start, self._inject = start, inject

            def start(self, argv, env, cwd):
                self.starts += 1
                return self._start

            def inject_event(self, payload):
                if self._inject is not None:
                    raise self._inject

            def stop(self):
                self.stops += 1

        cases = (
            ("hermes-gateway", Harness(start=False), "gateway-start-failed"),
            ("hermes-gateway", Harness(inject=OSError("stdin closed")),
             "gateway-inject-unsupported"),
        )
        for index, (lane, harness, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                data_dir = self._data_dir("hermes-gateway-stop-%d" % index)
                result = mod.run_hermes_lane(
                    lane, root, data_dir, "cdf4c76", None,
                    command_runner=runner, gateway_harness=harness)
                self.assertEqual(result["reason"], reason, result)
                self.assertEqual(harness.starts, 1)
                self.assertEqual(harness.stops, 1)
        self.assertEqual(len(probes), 0)

        # The chat probes start no gateway process at all: a deadline and a
        # nonzero exit leave nothing running to stop.
        def stalling(argv, **kwargs):
            if "chat" in argv:
                return None
            return runner(argv, **kwargs)

        for index, (stand, reason) in enumerate((
                (stalling, "deadline"), (runner, "hermes-delivery-unverified"))):
            data_dir = self._data_dir("hermes-chat-exit-%d" % index)
            result = mod.run_hermes_lane(
                "hermes-provider-mode", root, data_dir, "cdf4c76", None,
                command_runner=stand)
            self.assertEqual(result["reason"], reason, result)

    def test_telemetry_alone_is_not_hermes_delivery(self):
        # Plan-critic PC-25 and PC-26: a Hermes probe that reaches no delivery
        # path still writes under ops/ and to the decision log. The session
        # registry is written before the inject kill switch is honoured, a
        # tool call appends operation-ring entries with no injection gate, and
        # the session-start tool logs status=silent when injection is off.
        # Delivery evidence is affirmative: an injected decision line with at
        # least one id, or a delivery ledger holding rows.
        mod = self._load()
        data_dir = self._data_dir("hermes-telemetry-only")
        ops = data_dir / "ops"
        ops.mkdir(parents=True)
        decisions = data_dir / "zmem-decisions.log"
        ring = "%s.log" % ("c" * 64)
        telemetry = {
            "sessions.jsonl": '{"session_id": "fixture"}\n',
            ring: '{"op": "append"}\n',
            "%s.delivery-ended" % ("a" * 32): "1\n",
            "%s.ledger.tmp.%s" % ("a" * 32, "d" * 32): '{"id": "m1"}\n',
            "%s.ledger" % ("a" * 32): '{"entries": []}\n',
            "%s.ledger.seg.%s" % ("a" * 32, "e" * 32): "\n",
        }
        for name, body in telemetry.items():
            (ops / name).write_text(body, encoding="utf-8")
        decisions.write_text(
            "[1] zmem-hook status=silent reason=inject-disabled ids=[] all=[]\n",
            encoding="utf-8")

        for baseline in (set(), None, {ring}, mod._ops_baseline(ops)):
            self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0, baseline,
                                                    seeded_row="m1"),
                             baseline)

        # The compacted base ledger is delivery: the JSON object the
        # compactor writes (delivery_ledger._compact_one_pass).
        ledger = "%s.ledger" % ("a" * 32)
        (ops / ledger).write_text(
            '{"entries": [{"id": "m1", "moment": "session_start", "ts": 1, '
            '"text": "x"}]}\n', encoding="utf-8")
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, 0, set(),
                                               seeded_row="m1"))
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, 0, seeded_row="m1"))
        self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0, {ledger},
                                                seeded_row="m1"))

        # Only a decision line written after the baseline counts, and only an
        # injected one: a silent line already in the log is not re-read.
        with decisions.open("a", encoding="utf-8") as handle:
            handle.write("[2] zmem-hook status=injected reason=omitted "
                         "ids=[] all=['m1']\n")
        pre_size = decisions.stat().st_size
        with decisions.open("a", encoding="utf-8") as handle:
            handle.write("[3] zmem-hook status=injected reason=ok "
                         "ids=['m1', 'm2'] all=['m1', 'm2']\n")
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, pre_size, {ledger},
                                               seeded_row="m1"))
        with decisions.open("a", encoding="utf-8") as handle:
            handle.write("[4] zmem-hook status=silent reason=disabled "
                         "ids=[] all=[]\n")
        self.assertFalse(mod._delivery_evidence(
            data_dir, decisions, decisions.stat().st_size, {ledger}, seeded_row="m1"))

    def test_real_ledger_record_is_hermes_delivery_without_a_decision_line(self):
        # Plan-critic PC-27: an automatic Hermes injection writes no decision
        # line, and record() compacts its segment into the session's base
        # ledger, which keeps its file name. The probe must see a real
        # delivery on first use and on a reused data dir, and must not see
        # one when nothing was delivered. This drives the real record path.
        scripts = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
        sys.path.insert(0, str(scripts))
        try:
            from storelib import delivery_ledger
        finally:
            sys.path.remove(str(scripts))
        mod = self._load()
        data_dir = self._data_dir("hermes-real-ledger")
        ops = data_dir / "ops"
        decisions = data_dir / "zmem-decisions.log"
        session = "canary-real-ledger-session"
        row = {"id": "11111111-1111-4111-8111-111111111111", "content": "fixture"}

        baseline = mod._ops_baseline(ops)
        self.assertEqual(baseline, {})
        delivery_ledger.record(str(data_dir), session, [row], "session_start")
        self.assertFalse(decisions.exists())
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, 0, baseline,
                                               seeded_row=row["id"]))
        ledger = Path(delivery_ledger.ledger_path(str(data_dir), session))
        self.assertTrue(ledger.is_file(), sorted(p.name for p in ops.iterdir()))
        self.assertTrue(mod._holds_delivery(ledger, row["id"]))

        # Nothing new since a baseline taken now.
        settled = mod._ops_baseline(ops)
        self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0, settled,
                                                seeded_row=row["id"]))

        # A reused data dir: the second delivery lands in the same base
        # ledger file, so a name-only baseline would miss it.
        row2 = dict(row, id="22222222-2222-4222-8222-222222222222")
        delivery_ledger.record(str(data_dir), session, [row2], "user_prompt")
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, 0, settled,
                                               seeded_row=row2["id"]))
        self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0, {ledger.name},
                                                seeded_row=row2["id"]))

    def test_same_size_same_time_ledger_rewrite_is_fresh(self):
        # Plan-critic PC-27: compaction rewrites the base ledger in place. A
        # rewrite that lands on the same size and the same timestamp must
        # still read as changed, so the baseline carries a content digest.
        mod = self._load()
        data_dir = self._data_dir("hermes-same-size-rewrite")
        ops = data_dir / "ops"
        ops.mkdir(parents=True)
        ledger = ops / ("%s.ledger" % ("a" * 32))
        decisions = data_dir / "zmem-decisions.log"
        delivered = '{"entries": [{"id": "m"}]}'
        # Same length as the settled file, and written with the settled
        # timestamp: a size+mtime baseline cannot see it. The settled file
        # holds no entry where the delivered one does.
        empty = '{"entries": [%s]}' % (" " * (len(delivered) - len('{"entries": []}')))
        self.assertEqual(len(empty), len(delivered))
        ledger.write_text(empty, encoding="utf-8")
        stat = ledger.stat()
        settled = mod._ops_baseline(ops)
        self.assertEqual(len(settled[ledger.name]), 3)
        self.assertIsNotNone(settled[ledger.name][2])
        ledger.write_text(delivered, encoding="utf-8")
        os.utime(ledger, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual((ledger.stat().st_size, ledger.stat().st_mtime_ns),
                         (stat.st_size, stat.st_mtime_ns))
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, 0, settled,
                                               seeded_row="m"))

        # Byte-identical content with the same size and time is not a change.
        settled = mod._ops_baseline(ops)
        ledger.write_text(delivered, encoding="utf-8")
        os.utime(ledger, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(ledger.stat().st_mtime_ns, stat.st_mtime_ns)
        self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0, settled,
                                                seeded_row="m"))

        # Plan-critic PC-27, round 15: a ledger larger than a digest prefix
        # whose change lands only in the tail. Padding of one mebibyte and a
        # tail entry whose id changes; same size, same timestamp.
        def big(tail_id):
            return ('{"entries": [{"text": "%s", "id": "%s"}]}'
                    % ("x" * (1 << 20), tail_id))
        before = big("11111111")
        ledger.write_text(before, encoding="utf-8")
        os.utime(ledger, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        big_stat = ledger.stat()
        settled = mod._ops_baseline(ops)
        ledger.write_text(big("22222222"), encoding="utf-8")
        os.utime(ledger, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(ledger.stat().st_size, big_stat.st_size)
        self.assertEqual(ledger.stat().st_mtime_ns, big_stat.st_mtime_ns)
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, 0, settled,
                                               seeded_row="22222222"))

    def test_unreadable_current_identity_is_never_fresh(self):
        # Plan-critic PC-29, round 15: a valid baseline, no delivery, and a
        # transient failure of the after-probe identity read while the content
        # read succeeds. The old ledger must not become fresh evidence.
        mod = self._load()
        data_dir = self._data_dir("hermes-current-identity")
        ops = data_dir / "ops"
        ops.mkdir(parents=True)
        ledger = ops / ("%s.ledger" % ("a" * 32))
        decisions = data_dir / "zmem-decisions.log"
        ledger.write_text('{"entries": [{"id": "m1"}]}\n', encoding="utf-8")
        settled = mod._ops_baseline(ops)
        self.assertFalse(mod._delivery_evidence(data_dir, decisions, 0, settled,
                                                seeded_row="m1"))

        real_identity = mod._ops_identity
        with unittest.mock.patch.object(
                mod, "_ops_identity", return_value=None):
            self.assertIsNone(mod._ops_identity(ledger, ledger.stat()))
            self.assertTrue(mod._holds_delivery(ledger, "m1"))
            self.assertFalse(
                mod._delivery_evidence(data_dir, decisions, 0, settled,
                                       seeded_row="m1"))
        self.assertEqual(mod._ops_identity, real_identity)

    def test_unknown_decision_baseline_hides_old_injection_lines(self):
        # Plan-critic PC-33: an existing decision log whose size could not be
        # read at baseline time must not be treated as an empty one, or its
        # old injected line would count as a fresh delivery.
        mod = self._load()
        data_dir = self._data_dir("hermes-decision-baseline")
        decisions = data_dir / "zmem-decisions.log"
        self.assertEqual(mod._decision_baseline(decisions), 0)
        decisions.write_text(
            "[1] zmem-hook status=injected reason=ok ids=['old'] all=['old']\n",
            encoding="utf-8")
        size = decisions.stat().st_size
        self.assertEqual(mod._decision_baseline(decisions), size)

        def refused(self):
            raise PermissionError("stat refused")

        with unittest.mock.patch.object(mod.Path, "stat", refused):
            self.assertIsNone(mod._decision_baseline(decisions))
            self.assertFalse(mod._delivery_evidence(data_dir, decisions, None, {},
                                                    seeded_row="old"))
        self.assertEqual(mod._decision_baseline(decisions), size)
        self.assertFalse(mod._delivery_evidence(data_dir, decisions, None, {},
                                                seeded_row="old"))

        # A known baseline reads only what was appended, and the ledger arm
        # gives independent evidence when the decision baseline is unknown.
        with decisions.open("a", encoding="utf-8") as handle:
            handle.write("[2] zmem-hook status=injected reason=ok "
                         "ids=['new'] all=['new']\n")
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, size, {},
                                               seeded_row="new"))
        segment = data_dir / "ops" / ("%s.ledger.seg.%s" % ("a" * 32, "b" * 32))
        segment.parent.mkdir(parents=True)
        segment.write_text('{"id": "m1"}\n', encoding="utf-8")
        self.assertTrue(mod._delivery_evidence(data_dir, decisions, None, {},
                                               seeded_row="m1"))

    def test_incomplete_baseline_never_proves_delivery(self):
        # Plan-critic PC-29: a baseline that could not be captured must not
        # read as a proven-empty directory, and a file whose identity could
        # not be read must never count as fresh.
        mod = self._load()
        data_dir = self._data_dir("hermes-baseline-unknown")
        ops = data_dir / "ops"
        ops.mkdir(parents=True)
        decisions = data_dir / "zmem-decisions.log"
        segment = ops / ("%s.ledger.seg.%s" % ("a" * 32, "b" * 32))
        segment.write_text('{"id": "m1"}\n', encoding="utf-8")

        # A failed listing: the ledger arm is withheld even though a ledger
        # holds rows; a fresh injected decision line still carries it.
        self.assertFalse(mod._delivery_evidence(
            data_dir, decisions, 0, mod._BASELINE_UNKNOWN, seeded_row="m1"))
        decisions.write_text(
            "[1] zmem-hook status=injected reason=ok ids=['m1'] all=['m1']\n",
            encoding="utf-8")
        self.assertTrue(mod._delivery_evidence(
            data_dir, decisions, 0, mod._BASELINE_UNKNOWN, seeded_row="m1"))

        # The listing itself failing is reported as unknown, not as empty.
        unreadable_ops = data_dir / "unreadable"
        unreadable_ops.write_text("not a directory", encoding="utf-8")
        self.assertEqual(mod._ops_baseline(data_dir / "absent"), {})
        # A file where ops/ should be is not a directory a ledger can appear
        # in: empty. A listing refused for any other reason is unknown.
        self.assertEqual(mod._ops_baseline(unreadable_ops), {})
        with unittest.mock.patch.object(
                mod.Path, "iterdir", side_effect=PermissionError("refused")):
            self.assertIs(mod._ops_baseline(ops), mod._BASELINE_UNKNOWN)

        # One unreadable file in a readable listing.
        def refused(self):
            raise PermissionError("stat refused")

        with unittest.mock.patch.object(
                type(ops), "iterdir", return_value=iter([segment, ops / "x"])), \
            unittest.mock.patch.object(mod.Path, "stat", refused):
            partial = mod._ops_baseline(ops)
        self.assertEqual(sorted(partial), sorted(["x", segment.name]))
        self.assertTrue(all(value is None for value in partial.values()))
        self.assertFalse(mod._delivery_evidence(
            data_dir, decisions, decisions.stat().st_size, partial, seeded_row="m1"))

    def test_hermes_lane_passes_on_a_real_provider_delivery(self):
        # Plan-critic PC-28: the lane must be able to deliver. A stand-in
        # `hermes chat` loads the adapter copy the lane installed and runs the
        # REAL provider hook against the lane's seeded isolated store. The
        # stand-in is not a pinned Hermes checkout (none on this machine); it
        # proves the lane's env, seed and evidence agree, not Hermes itself.
        mod = self._load()
        fake_hermes = FakeExecutable("hermes", b"#!/bin/sh\n",
                                     b"Hermes 0.21.1\n")
        root = fake_hermes.path.parent
        head = "cdf4c76" + "0" * 32
        calls = []

        def stand_in(argv, *, expect_injection=True, **kwargs):
            env = kwargs["env"]
            cwd = kwargs["cwd"]
            argv = [str(a) for a in argv]
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0,
                                                   fake_hermes.version, b"")
            if "rev-parse" in argv:
                return subprocess.CompletedProcess(argv, 0, head, b"")
            calls.append((argv, dict(env)))
            # The lane hands its child an env with injection enabled: the
            # exec-form kill switch is what made the lanes undeliverable.
            self.assertEqual(env.get("ZMEM_INJECT", "1") != "0",
                             expect_injection, env)
            agent = types.ModuleType("agent")
            runtime = types.ModuleType("agent.memory_provider")
            runtime.MemoryProvider = type("MemoryProvider", (), {})
            agent.memory_provider = runtime
            with unittest.mock.patch.dict(os.environ, env, clear=True), \
                    _temporary_modules({
                        "agent": agent,
                        "agent.memory_provider": runtime,
                    }), \
                    unittest.mock.patch.object(sys, "dont_write_bytecode", True):
                # Hermes starts with the lane env, so it never writes
                # bytecode into the copied source.
                # The Hermes runtime places agent.memory_provider on the
                # path; here a minimal stand-in stands in for it.
                adapter = (Path(cwd).parent / "hermes-home" / "plugins"
                           / "memory" / "zmem")
                spec = importlib.util.spec_from_file_location(
                    "zmem_canary_provider_%d" % len(calls), adapter / "__init__.py")
                plugin = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(plugin)
                spec = importlib.util.spec_from_file_location(
                    "zmem_canary_transport_%d" % len(calls), adapter / "transport.py")
                transport = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(transport)
                deadline_exec = transport.DeadlineExecutor()
                deadline_exec.run = lambda fn, _s: fn()
                scheduler = fake_executor.FakeExecutor()
                original_submit = scheduler.submit
                scheduler.submit = lambda fn, delay_s=None: original_submit(
                    fn, 0.0 if delay_s is None else delay_s)
                provider = plugin.ZmemMemoryProvider(
                    scheduler=scheduler, deadline=deadline_exec)
                prompt = argv[argv.index("-q") + 1]
                result = provider.pre_llm_call(
                    session_id=mod.CANARY_SESSION_ID, user_message=prompt)
            calls[-1][1]["result"] = result
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        data_dir = self._data_dir("hermes-real-delivery")
        seeded = []
        real_seed = mod.seed_row

        def capture_seed(*args, **kwargs):
            seeded.append(real_seed(*args, **kwargs))
            return seeded[-1]

        with unittest.mock.patch.object(mod, "seed_row", capture_seed):
            provider_lane = mod.run_hermes_lane(
                "hermes-provider-mode", root, data_dir / "prov", "cdf4c76",
                None, command_runner=stand_in)
        self.assertEqual(provider_lane["verdict"], "pass", provider_lane)
        self.assertEqual(provider_lane["reason"], "hermes-delivery-verified")
        # The seed's own store writes are baseline, not probe writes.
        self.assertNotIn("inventory-", provider_lane["notes"])
        self.assertEqual(len(calls), 1)
        fence = calls[0][1]["result"].get("context")
        self.assertIsNotNone(fence)
        self.assertIn(mod.MARKER, fence)
        # An automatic provider injection writes no decision line: the
        # evidence is a delivery ledger holding the seeded row.
        ops = data_dir / "prov" / "ops"
        self.assertTrue(any(mod._holds_delivery(path, seeded[0]) for path in ops.iterdir()),
                        sorted(path.name for path in ops.iterdir()))

        # Control: the same delivery path with the exec-form kill switch the
        # lane used to run under cannot deliver, and the lane says so.
        def silenced(argv, **kwargs):
            kwargs["env"]["ZMEM_INJECT"] = "0"
            kwargs["expect_injection"] = False
            return stand_in(argv, **kwargs)

        compat = mod.run_hermes_lane(
            "hermes-compat-mode", root, data_dir / "compat", "cdf4c76", None,
            command_runner=silenced)
        self.assertEqual(compat["verdict"], "fail", compat)
        self.assertEqual(compat["reason"], "hermes-delivery-unverified")
        self.assertNotIn("inventory-", compat["notes"])

    def test_hermes_seed_failure_is_a_structured_fail(self):
        # Nothing to deliver is its own reason, never "delivery unverified".
        mod = self._load()
        fake_hermes = FakeExecutable("hermes", b"#!/bin/sh\n", b"Hermes 0.21.1\n")
        root = fake_hermes.path.parent
        head = "cdf4c76" + "0" * 32
        probes = []

        def runner(argv, **kwargs):
            argv = [str(a) for a in argv]
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0, fake_hermes.version, b"")
            if "rev-parse" in argv:
                return subprocess.CompletedProcess(argv, 0, head, b"")
            probes.append(argv)
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        data_dir = self._data_dir("hermes-seed-failed")
        with unittest.mock.patch.object(
                mod, "seed_row", return_value=None), \
            unittest.mock.patch.object(
                mod, "_run_hermes_probe", side_effect=AssertionError("probe ran")):
            result = mod.run_hermes_lane(
                "hermes-provider-mode", root, data_dir, "cdf4c76", None,
                command_runner=runner)
        self.assertEqual(result["verdict"], "fail", result)
        self.assertEqual(result["reason"], "hermes-seed-failed")
        self.assertNotIn("inventory-", result["notes"])

    def test_lane_changes_only_canary_inventory(self):
        """Issue #96 AC6: only the allowed canary-data paths change across a
        lane run; operator-config and host-roots stay byte-identical; a
        symlink escaping its declared root fails the lane."""
        mod = self._load()
        fake_z = FakeExecutable.from_fixture("zcode")
        data_dir = self._data_dir("inv")
        # Pre-seed an operator config and a host-roots copy BEFORE the lane
        # so the run must leave them untouched.
        (data_dir / "operator-config" / "codex").mkdir(parents=True)
        (data_dir / "operator-config" / "codex" / "hooks.state").write_text(
            "{}", encoding="utf-8")
        result = mod.run_exec_form_lane(
            "zcode", REPO_ROOT, data_dir, None,
            resolve_executable=lambda name: str(fake_z.path)
            if name == "zcode" else None,
            command_runner=self._fake_runner(children_stdout=b"{}\n"))
        inventories = result["inventories"]
        self.assertEqual(
            inventories["operator-config"]["before"],
            inventories["operator-config"]["after"])
        self.assertEqual(inventories["host-roots"]["before"],
                         inventories["host-roots"]["after"])
        allowed = {"store.sqlite", "store.sqlite-wal", "store.sqlite-shm",
                   "store.sqlite-journal", "zmem-decisions.log",
                   "zmem-bg.log"}
        before = {e["path"] for e in inventories["canary-data"]["before"]}
        for entry in inventories["canary-data"]["after"]:
            path = entry["path"]
            if entry["path"] in before and \
                    entry in inventories["canary-data"]["before"]:
                continue
            top = path.split("/")[0]
            if path in allowed or top in allowed or top == "ops":
                continue
            self.fail("unexpected canary-data change: %s" % path)
        # A symlink escaping its declared root fails the lane.
        escape = self._data_dir("inv-escape")
        (escape / "operator-config").mkdir(parents=True)
        (escape / "host-roots").mkdir(parents=True)
        target = Path(tempfile.mkdtemp(prefix="zmem-escape-"))
        atexit.register(shutil.rmtree, target, True)
        link = escape / "host-roots" / "escaped"

        def make_junction(path, destination):
            subprocess.run(
                [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "mklink",
                 "/J", str(path), str(destination)],
                cwd=escape, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10, check=True)

        try:
            try:
                os.symlink(str(target), str(link), target_is_directory=True)
            except OSError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) != 1314:
                    raise
                make_junction(link, target)
            result = mod.run_zcode_duplicate_lane(
                REPO_ROOT, escape, None, command_runner=self._fake_runner())
            notes = result["notes"]
            self.assertIn("symlink-escape", notes, notes)
        finally:
            if os.path.lexists(link):
                if os.name == "nt":
                    os.rmdir(link)
                else:
                    link.unlink()

        if os.name == "nt":
            self.assertEqual(mod._normalize_windows_link_target(r"\\?\C:\fixture"),
                             r"C:\fixture")
            self.assertEqual(mod._normalize_windows_link_target(r"\\?\UNC\server\share\fixture"),
                             r"\\server\share\fixture")
            self.assertEqual(mod._normalize_windows_link_target(r"\\?\Volume{abc}\fixture"),
                             r"\\?\Volume{abc}\fixture")
            # Exercise an in-root junction even when symlink creation is allowed.
            host_root = escape / "host-roots"
            inside = host_root / "inside"
            inside.mkdir()
            (inside / "marker").write_text("fixture", encoding="utf-8")
            junction = host_root / "junction"
            try:
                make_junction(junction, inside)
                entries = mod.snapshot_root(host_root)
                by_path = {entry["path"]: entry for entry in entries}
                self.assertEqual(by_path["junction"]["kind"], "symlink")
                self.assertNotIn("junction/marker", by_path)
                self.assertIn("inside/marker", by_path)
                self.assertFalse(mod._symlink_escape(entries, host_root))
            finally:
                if os.path.lexists(junction):
                    os.rmdir(junction)

    def test_inventory_directory_errors_do_not_produce_partial_results(self):
        mod = self._load()
        root = self._data_dir("inventory-scan")
        nested = root / "nested"
        nested.mkdir(parents=True)
        (nested / "child").write_text("child", encoding="utf-8")
        scan = os.scandir

        def open_with_failure(target, error):
            def open_directory(path):
                if Path(path) == target:
                    raise error
                return scan(path)
            return unittest.mock.patch.object(os, "scandir", new=open_directory)

        for target in (root, nested):
            for error in (PermissionError(errno.EACCES, "injected refusal"),
                          OSError(errno.EIO, "injected scan error")):
                with self.subTest(target=target.name, error=error), open_with_failure(target, error):
                    with self.assertRaises(type(error)) as caught:
                        mod.snapshot_root(root)
                    self.assertIs(caught.exception, error)

        with open_with_failure(nested, FileNotFoundError("vanished directory")):
            self.assertEqual(mod.snapshot_root(root), [])
        self.assertEqual(mod.snapshot_root(root / "absent"), [])

        for error in (OSError(errno.EIO, "injected iteration error"),
                      FileNotFoundError("directory disappeared during enumeration")):
            @contextmanager
            def open_with_iteration_failure(path):
                with scan(path) as rows:
                    def partial_rows():
                        yield next(rows)
                        raise error
                    yield partial_rows() if Path(path) == nested else rows

            with self.subTest(error=error), unittest.mock.patch.object(
                    os, "scandir", new=open_with_iteration_failure):
                with self.assertRaises(type(error)) as caught:
                    mod.snapshot_root(root)
                self.assertIs(caught.exception, error)

    def test_inventory_entry_errors_do_not_produce_partial_results(self):
        mod = self._load()
        root = self._data_dir("inventory-entry-errors")
        file_path = root / "sample"
        file_path.write_text("sample", encoding="utf-8")
        denial = PermissionError(errno.EACCES, "injected entry refusal")

        with unittest.mock.patch.object(Path, "read_bytes", side_effect=denial):
            with self.assertRaises(PermissionError) as caught:
                mod.snapshot_root(root)
            self.assertIs(caught.exception, denial)

        metadata = unittest.mock.Mock(side_effect=denial)
        fake_entry = types.SimpleNamespace(path=str(file_path), stat=metadata)

        @contextmanager
        def one_entry(path):
            self.assertEqual(Path(path), root)
            yield iter([fake_entry])

        with unittest.mock.patch.object(os, "scandir", new=one_entry):
            with self.assertRaises(PermissionError) as caught:
                mod.snapshot_root(root)
            self.assertIs(caught.exception, denial)
            metadata.assert_called_once_with(follow_symlinks=False)

            metadata.side_effect = None
            metadata.return_value = types.SimpleNamespace(st_mode=mod.stat.S_IFLNK)
            with unittest.mock.patch.object(os, "readlink", side_effect=denial):
                with self.assertRaises(PermissionError) as caught:
                    mod.snapshot_root(root)
                self.assertIs(caught.exception, denial)

    def test_ids_grounding_is_field_scoped(self):
        """F-001: the seeded row must ground ONLY via the ids=[...] field —
        a row present solely in the pre-gate all=[...] list must NOT pass
        (the gate/budget-filtered row is exactly the silent no-injection
        case the canary exists to catch)."""
        mod = self._load()
        row = "abc-123"
        grounded = ("[1700000000] zmem-hook status=injected reason=injected "
                    "ids=['%s'] all=['%s'] sid=s" % (row, row))
        all_only = ("[1700000000] zmem-hook status=silent reason=gated "
                    "ids=[] all=['%s'] sid=s" % row)
        other_only = ("[1700000000] zmem-hook status=injected reason=injected "
                      "ids=['other'] all=['other'] sid=s")
        no_ids = "[1700000000] zmem-hook status=silent reason=empty-pool sid=s"
        self.assertTrue(mod.line_ids_ground_row(grounded, row))
        self.assertFalse(mod.line_ids_ground_row(all_only, row),
                         "row only in all=[...] must not ground")
        self.assertFalse(mod.line_ids_ground_row(other_only, row))
        self.assertFalse(mod.line_ids_ground_row(no_ids, row))

    def test_fresh_decision_line_compares_bytes_not_chars(self):
        """F-012: freshness compares st_size (bytes) against the same domain —
        a pre-existing multi-byte UTF-8 log must not make a genuinely fresh
        line read as stale (chars < bytes)."""
        mod = self._load()
        d = Path(tempfile.mkdtemp(prefix="zmem-canary-fresh-"))
        self.addCleanup(shutil.rmtree, d, True)
        log = d / "zmem-bg.log"
        log.write_text("é" * 200 + "\n", encoding="utf-8")  # 200 chars
        pre_size = log.stat().st_size
        # The multi-byte property that broke the old chars-vs-bytes compare:
        # 200 é = 400 bytes (+ line ending), so bytes strictly exceed chars.
        self.assertGreater(pre_size, 200 * len("é".encode("utf-8")) - 1)
        line = ("[1700000001] zmem-hook status=injected reason=injected "
                "ids=['x'] all=['x'] sid=s\n")
        with log.open("a", encoding="utf-8") as fh:
            fh.write(line)
        self.assertEqual(mod.fresh_decision_line(log, pre_size), line.strip())
        # Stale domain: pre_size at-or-above the current size => None.
        self.assertIsNone(mod.fresh_decision_line(log, log.stat().st_size))
        self.assertIsNone(mod.fresh_decision_line(log, log.stat().st_size + 1))

    def test_seed_row_swallows_spawn_exceptions(self):
        """F-005: seed spawn failures (timeout, missing interpreter, locked
        store) must return None — main then emits the documented seed-failed
        verdict + exit 4 — never a bare traceback."""
        import subprocess as sp

        mod = self._load()
        for exc in (sp.TimeoutExpired(cmd="store.py", timeout=120),
                    FileNotFoundError("python"),
                    PermissionError("locked")):
            with self.subTest(exc=type(exc).__name__):
                with unittest.mock.patch.object(
                        mod.subprocess, "run", side_effect=exc):
                    self.assertIsNone(
                        mod.seed_row({}, REPO_ROOT, "ns", _TMP))

    def test_namespace_delay_within_pin(self):
        """#351 B7: a namespace resolution slower than the launcher's old 2s
        default (zmem-launch.js DEFAULT_NAMESPACE_RESOLVE_MS) but within the
        new 30s pin stays inside budget — the pin must be present in every
        driven child's env (at base the pin is ABSENT and the 2s default
        falls back to user:global under load, so the seeded row goes
        missing)."""
        import time as _time

        mod = self._load()
        d = self._data_dir("ns-pin")
        env = mod.build_child_env("claude", REPO_ROOT, d)
        # The regression pin itself: absent at base.
        self.assertEqual(env.get("ZMEM_NAMESPACE_RESOLVE_MS"), "30000")
        # Issue #649: the real `claude` child needs a relocated login.
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}):
            moved = mod.build_child_env("claude", REPO_ROOT, d)
        self.assertEqual(moved.get("CLAUDE_CONFIG_DIR"), str(d))
        # The discriminating delay window: beyond the old 2000ms default,
        # within the pinned budget.
        delay_ms = 2100
        self.assertGreater(delay_ms, 2000,
                           "the simulated delay must exceed the old default")
        self.assertLess(delay_ms, int(env["ZMEM_NAMESPACE_RESOLVE_MS"]),
                        "the simulated delay must stay within the pin")

        class SlowHostModule:
            """Stand-in host module whose resolver is slower than the old
            launcher default — the shape B7 observed under load."""

            @staticmethod
            def resolve_namespace(path):
                _time.sleep(delay_ms / 1000.0)
                return "project:slow-resolver"

        ns = mod.resolve_namespace(SlowHostModule, d / "workdir")
        self.assertEqual(ns, "project:slow-resolver",
                         "a >2s resolution must still complete and ground "
                         "the seed namespace")

    def test_seed_retry_transient_then_success(self):
        """#351 D1: a TRANSIENT seed spawn failure (TimeoutExpired / OSError,
        the observed under-load shapes) retries and succeeds — the row seeds,
        no seed-failed verdict path — with the attempt=N suffix on the retry
        diagnostic."""
        import contextlib
        import io

        mod = self._load()
        ok = subprocess.CompletedProcess(
            ["store.py"], 0, '{"id": "row-retry-ok"}\n', "")
        for transient in (subprocess.TimeoutExpired(cmd="store.py",
                                                    timeout=120),
                          OSError("locked")):
            with self.subTest(exc=type(transient).__name__):
                calls = []

                def fake_run(*a, **kw):
                    calls.append(1)
                    if len(calls) == 1:
                        raise transient
                    return ok

                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    with unittest.mock.patch.object(mod.subprocess, "run",
                                                    side_effect=fake_run):
                        row = mod.seed_row({}, REPO_ROOT, "ns", _TMP)
                self.assertEqual(row, "row-retry-ok")
                self.assertEqual(len(calls), 2,
                                 "exactly one retry after a transient "
                                 "failure")
                self.assertIn("attempt=1", err.getvalue(),
                              "the retry diagnostic carries attempt=N")

    def test_seed_permanent_failure_fails_fast(self):
        """#351 D1: PERMANENT seed failures (rc!=0, unparseable output) fail
        IMMEDIATELY — no retry burn, the documented seed-failed message
        shapes intact (a deterministic store error does not heal by
        re-running)."""
        import contextlib
        import io

        mod = self._load()
        for proc, needle in (
            (subprocess.CompletedProcess(["store.py"], 3, "", "boom"),
             "seed failed rc=3"),
            (subprocess.CompletedProcess(["store.py"], 0, "not json\n", ""),
             "seed output not parseable"),
        ):
            with self.subTest(needle=needle):
                calls = []

                def fake_run(*a, **kw):
                    calls.append(1)
                    return proc

                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    with unittest.mock.patch.object(mod.subprocess, "run",
                                                    side_effect=fake_run):
                        self.assertIsNone(
                            mod.seed_row({}, REPO_ROOT, "ns", _TMP))
                self.assertEqual(len(calls), 1,
                                 "permanent failures never burn a retry")
                self.assertIn(needle, err.getvalue())

    def test_resolve_override_rejects_non_files_and_still_finds_which(self):
        """F-004/F-014: _resolve_override must refuse directories (skip
        contract, no spawn crash) on EVERY platform, and the shutil.which
        fallback must still resolve a bare executable name on every platform
        (the PATHEXT branch stays Windows-e2e-gated above)."""
        mod = self._load()
        self.assertIsNone(mod._resolve_override(_TMP))  # an existing directory
        resolved = mod._resolve_override(Path(sys.executable).name)
        self.assertIsNotNone(resolved, "bare interpreter name must resolve via which")

    def test_canary_fails_when_fresh_line_lacks_seeded_row(self):
        """F-011 consumer bite (critic NEW-02): a run where the hook fires a
        fresh decision line whose ids=[...] is NON-EMPTY but does NOT carry
        the seeded row must exit 3 via the ids-grounding consumer — deleting
        that consumer must turn this test red (the --no-seed e2e only pins
        the row_id-is-None branch)."""
        import contextlib
        import io

        mod = self._load()
        d = Path(tempfile.mkdtemp(prefix="zmem-canary-grounding-"))
        self.addCleanup(shutil.rmtree, d, True)
        line = ("[1700000000] zmem-hook status=injected reason=injected "
                "ids=['decoy-row-uuid'] all=['decoy-row-uuid'] sid=s\n")

        def fake_self_test(args, env, workdir):
            # Stand-in for the real drive: the hook "fires" and appends a
            # fresh decision line whose ids carry an UNRELATED post-gate row
            # (the ids-non-empty-without-seeded-id shape, e.g. a namespace
            # mismatch) to the #129 decisions log. Appending at drive time
            # keeps the freshness heuristic honest (pre_size snapshot happens
            # before this).
            with (Path(args.data_dir) / "zmem-decisions.log").open(
                    "a", encoding="utf-8") as fh:
                fh.write(line)
            # The rendered fence DOES carry the marker (seed succeeded) — so
            # the self-test marker check passes and the ONLY path to exit 3
            # is the ids-grounding consumer. Bite-proof: with the consumer
            # disabled this test returns 0 (pass) and fails.
            envelope = json.dumps(
                {"hookSpecificOutput": {"additionalContext":
                                        "ctx %s ctx" % mod.MARKER}})
            return 0, envelope + "\n"

        captured = []
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            with unittest.mock.patch.object(mod, "self_test", fake_self_test):
                with unittest.mock.patch.object(
                        mod, "verdict_line",
                        lambda *a: captured.append(a)):
                    rc = mod.main([
                        "--host", "claude", "--self-test",
                        "--data-dir", str(d),
                    ])
        self.assertEqual(rc, 3, "ungrounded ids must exit no-row-id")
        self.assertEqual(len(captured), 1, buf.getvalue())
        verdict = captured[0]
        self.assertEqual(verdict[2], "fail")
        self.assertEqual(verdict[3], "no-row-id")
        # row_id must be NON-None here: this is the grounding consumer, not
        # the --no-seed / seed-failure branch.
        self.assertIsNotNone(verdict[5])

    def test_canary_reads_decisions_log_when_both_logs_exist(self):
        """Issue #129 regression: with BOTH a stale zmem-bg.log (pre-split
        deployment leftover holding a fresh-looking decoy decision line) and
        a zmem-decisions.log (holding the real fresh line), the canary must
        ground its verdict on the DECISIONS file — reading the legacy file
        instead would exit 3 (decoy ids never ground the seeded row)."""
        import contextlib
        import io

        mod = self._load()
        d = Path(tempfile.mkdtemp(prefix="zmem-canary-bothlogs-"))
        self.addCleanup(shutil.rmtree, d, True)
        seeded_id = "seeded-row-fixed-0000"
        stale = "[1700000000] zmem-hook status=silent reason=empty-pool sid=old\n"
        # Identical stale prefixes in BOTH files so the pre_size snapshot
        # cannot bias which file's tail reads as fresh.
        (d / "zmem-bg.log").write_text(stale, encoding="utf-8")
        (d / "zmem-decisions.log").write_text(stale, encoding="utf-8")
        good = ("[1700000001] zmem-hook status=injected reason=injected "
                "ids=['%s'] all=['%s'] sid=zmem-canary-selftest\n"
                % (seeded_id, seeded_id))
        decoy = ("[1700000001] zmem-hook status=injected reason=injected "
                 "ids=['legacy-decoy-row'] all=['legacy-decoy-row'] sid=old\n")

        def fake_self_test(args, env, workdir):
            # The drive appends the REAL fresh line to the decisions log and
            # a same-second decoy to the legacy bg log — a canary still
            # reading zmem-bg.log picks the decoy and fails to ground.
            with (Path(args.data_dir) / "zmem-decisions.log").open(
                    "a", encoding="utf-8") as fh:
                fh.write(good)
            with (Path(args.data_dir) / "zmem-bg.log").open(
                    "a", encoding="utf-8") as fh:
                fh.write(decoy)
            envelope = json.dumps(
                {"hookSpecificOutput": {"additionalContext":
                                        "ctx %s ctx" % mod.MARKER}})
            return 0, envelope + "\n"

        captured = []
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            with unittest.mock.patch.object(mod, "seed_row",
                                            lambda *a: seeded_id):
                with unittest.mock.patch.object(mod, "self_test",
                                                fake_self_test):
                    with unittest.mock.patch.object(
                            mod, "verdict_line",
                            lambda *a: captured.append(a)):
                        rc = mod.main([
                            "--host", "claude", "--self-test",
                            "--data-dir", str(d),
                        ])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertEqual(len(captured), 1, buf.getvalue())
        verdict = captured[0]
        self.assertEqual(verdict[2], "pass",
                         "the canary must ground on zmem-decisions.log when "
                         "both logs exist")
        self.assertEqual(verdict[5], seeded_id)


class CanaryHermeticityTest(unittest.TestCase):
    """Issue #351: ambient-coupling regressions for the canary's own seams —
    the driven-child env pins (build_child_env) and the session-start.sh
    cadence kill switch, exercised as the CI step / operator would hit them
    (subprocess drives with hostile ambient env, no unittest-layer
    scrubbing)."""

    # Ambient zmem/host vars stripped for the direct script drives (the
    # test_bg_log_sid.py _STRIP_ENV family plus the #351 marker/pin set).
    _SCRIPT_DRIVE_STRIP = (
        "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
        "ZMEM_PROJECT", "ZCODE_PROJECT_DIR", "CLAUDE_PROJECT_DIR",
        "CODEX_PROJECT_DIR", "ZMEM_SESSION", "CLAUDE_SESSION_ID",
        "ZCODE_SESSION_ID", "ZMEM_QUERY_CONTEXT", "ZMEM_INJECT",
        "ZMEM_INJECT_TOKEN_BUDGET", "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR",
        "ZMEM_EMBED_PROFILE", "ZMEM_TEST_NOW", "CLAUDE_PLUGIN_DATA",
        "ZCODE_PLUGIN_DATA", "ZMEM_ROOT", "ZCODE_PLUGIN_ROOT",
        "CLAUDE_PLUGIN_ROOT", "ZMEM_SESSION_CADENCE", "ZMEM_REMOTE_URL",
        "ZMEM_MCP_URL", "ZMEM_LAUNCHER_WATCHDOG_MS", "ZMEM_NAMESPACE_RESOLVE_MS",
        "ZMEM_CTX_BUDGET",
    )

    def _data_dir(self, name):
        d = Path(tempfile.mkdtemp(prefix="zmem-canary-%s-" % name))
        self.addCleanup(shutil.rmtree, d, True)
        return d

    @staticmethod
    def _bash():
        """A WORKING bash for driving the hook script. shutil.which("bash")
        alone resolves to the WSL relay on some Windows boxes (present but
        broken), so the known Git Bash locations are preferred first — the
        same candidate list hooks/zmem-launch.js resolveShell uses."""
        for cand in (os.environ.get("ZMEM_BASH_PATH"),
                     r"C:\Program Files\Git\usr\bin\bash.exe",
                     r"C:\Program Files\Git\bin\bash.exe"):
            if cand and Path(cand).is_file():
                return cand
        return shutil.which("bash")

    @staticmethod
    def _write_sentinel_store(path):
        """A stub store.py that records every invocation's argv (JSON lines)
        to $ZMEM_CANARY_TEST_SENTINEL and exits 0 — the sentinel proving
        whether a session-cadence child ever spawns."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "import json, os, sys\n"
            "sentinel = os.environ.get('ZMEM_CANARY_TEST_SENTINEL', '')\n"
            "if sentinel:\n"
            "    try:\n"
            "        with open(sentinel, 'a', encoding='utf-8') as fh:\n"
            "            fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "    except OSError:\n"
            "        pass\n"
            "sys.exit(0)\n",
            encoding="utf-8")
        return path

    @staticmethod
    def _sentinel_argv(sentinel):
        if not sentinel.is_file():
            return []
        out = []
        for line in sentinel.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out

    def test_vector_availability_keeps_lazy_provider_importable(self):
        from importlib.machinery import PathFinder
        from unittest import mock

        mod = load_canary_module()
        scripts_dir = str(REPO_ROOT / "skills" / "memory" / "scripts")

        def availability():
            self.assertIsNotNone(PathFinder.find_spec("managed_provider", sys.path))
            return {"available": False, "reason": "model_file_missing"}

        probe = mock.Mock(side_effect=availability)
        fake = types.SimpleNamespace(availability_status=probe)
        ambient_path = [path for path in sys.path if path != scripts_dir]
        with mock.patch.dict(os.environ, {"ZMEM_EMBEDDING_WORKER": "0"}), \
             mock.patch.object(sys, "path", ambient_path), \
             _temporary_modules({"embeddings": fake}):
            lanes = mod.lane_health(_TMP, Path(_TMP) / "absent.sqlite")

        probe.assert_called_once_with()
        self.assertEqual(lanes["vector"]["reason"], "model_file_missing")

    def test_worker_mode_canary_checks_local_model_checksum(self):
        from unittest import mock
        import types

        mod = load_canary_module()
        model_dir = Path(_TMP) / "models"
        model_dir.mkdir(parents=True, exist_ok=True)
        probe = mock.Mock(return_value={"available": True, "reason": "ok", "models_dir": str(model_dir)})
        checksum = mock.Mock(side_effect=[False, True])
        fake = types.SimpleNamespace(availability_status=probe, verify_checksum_cached=checksum)
        with mock.patch.dict(os.environ, {"ZMEM_EMBEDDING_WORKER": "1"}), \
             _temporary_modules({"embeddings": fake,
                                 "embed_profiles": types.SimpleNamespace(TOKENIZER_SHA256="pin")}):
            lanes = mod.lane_health(_TMP, Path(_TMP) / "absent.sqlite")
        probe.assert_called_once_with(purpose="write")
        self.assertEqual(lanes["vector"]["reason"], "model_checksum_mismatch")
        self.assertEqual(checksum.call_args_list, [
            mock.call(model_dir / "minilm.onnx"),
            mock.call(model_dir / "tokenizer.json", expected="pin"),
        ])

    def test_cadence_worker_not_started_with_knob(self):
        """#351 B8/C: with ZMEM_SESSION_CADENCE=0 in the driven child env no
        session-cadence child ever spawns from hooks/zmem-session-start.sh
        (asserted on a sentinel store.py stub recording invocations), and
        the canary's build_child_env carries the knob. With the knob unset
        (production default) the spawn DOES happen — the positive control a
        dead spawn site must fail."""
        # Unit half: the canary pins the kill switch for every driven child.
        mod = load_canary_module()
        env = mod.build_child_env("claude", REPO_ROOT, self._data_dir("knob"))
        self.assertEqual(env.get("ZMEM_SESSION_CADENCE"), "0")

        bash = self._bash()
        if not bash:
            self.skipTest("no bash on PATH")
        stub_root = self._data_dir("cadence-root")
        stub = self._write_sentinel_store(
            stub_root / "skills" / "memory" / "scripts" / "store.py")

        def drive(knob_value):
            tmp = self._data_dir("cadence-" + ("knob" if knob_value
                                               else "default"))
            sentinel = tmp / "sentinel.jsonl"
            child_env = {k: v for k, v in os.environ.items()
                         if k not in self._SCRIPT_DRIVE_STRIP}
            child_env.update({
                "ZMEM_ROOT": str(stub_root),
                "ZMEM_HOST": "zcode",
                "ZMEM_STORE": str(tmp / "store.sqlite"),
                "ZMEM_DATA": str(tmp),
                "ZMEM_NAMESPACE": "project:cadence-knob",
                "ZMEM_CTX_BUDGET": "25000",
                "ZMEM_MODEL_AUTODOWNLOAD": "0",
                "HOME": str(tmp / "home"),
                "USERPROFILE": str(tmp / "home"),
                "PYTHONUTF8": "1",
                "ZMEM_CANARY_TEST_SENTINEL": str(sentinel),
            })
            (tmp / "home").mkdir(exist_ok=True)
            if knob_value is not None:
                child_env["ZMEM_SESSION_CADENCE"] = knob_value
            r = subprocess.run(
                [bash, str(SESSION_START)],
                input=json.dumps({"session_id": "sess-cadence"}),
                capture_output=True, text=True, env=child_env, timeout=180,
                cwd=str(tmp))
            return r, sentinel

        import time as _t

        # Knob leg: no session-cadence invocation, ever — wait past the
        # wrapper's 15s race-guard delay (plus spawn overhead) so a would-be
        # worker had every chance to record before the assertion.
        r, sentinel = drive("0")
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        deadline = _t.monotonic() + 25
        while _t.monotonic() < deadline:
            _t.sleep(1)
        cadence_argv = [a for a in self._sentinel_argv(sentinel)
                        if "session-cadence" in a]
        self.assertEqual(
            cadence_argv, [],
            "ZMEM_SESSION_CADENCE=0 must skip the session-cadence worker "
            "(recorded argv: %r)" % (self._sentinel_argv(sentinel),))

        # Default leg (knob unset): the spawn MUST happen — a dead spawn
        # site must fail this positive control.
        r, sentinel = drive(None)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        deadline = _t.monotonic() + 75
        cadence_argv = []
        while _t.monotonic() < deadline:
            cadence_argv = [a for a in self._sentinel_argv(sentinel)
                            if "session-cadence" in a]
            if cadence_argv:
                break
            _t.sleep(2)
        self.assertTrue(
            cadence_argv,
            "the session-cadence worker must still spawn with the knob "
            "unset (production default unchanged)")

    def test_hostile_env_regression_direct_path(self):
        """#351 B1/B2 (the frozen C7 check as a fast unit pin): driving the
        canary binary DIRECTLY (the CI step / operator form — none of the
        unittest wrapper's env scrubbing) under hostile ambient project-dir
        markers pointing at a DECOY GIT REPO with an origin remote (its
        namespace can never equal the workdir's path key, so the divert is
        deterministic) plus a decoy session id must still end verdict=pass —
        STRIP_VARS neutralizes the family before any driven child runs."""
        decoy = self._data_dir("hostile-decoy")
        (decoy / "file.txt").write_text("decoy\n", encoding="utf-8")
        git = ["git", "-C", str(decoy), "-c", "core.hooksPath="]
        for argv in (
            ["init", "-q"],
            ["add", "-A"],
            ["-c", "user.email=canary@example.com", "-c", "user.name=canary",
             "-c", "commit.gpgsign=false", "commit", "-q", "-m", "decoy"],
            ["remote", "add", "origin",
             "https://example.com/hostile/canary-decoy.git"],
        ):
            # GIT_TERMINAL_PROMPT='0' as the EFFECTIVE env value per the
            # git-hygiene ratchet (the remote-add carries an https:// URL,
            # so this invocation is network-capable even though it never
            # contacts the network).
            subprocess.run(git + argv, check=True, capture_output=True,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})

        home = self._data_dir("hostile-home")
        d = self._data_dir("hostile-run")
        env = dict(os.environ)
        env.update({
            # The hostile marker family (launcher precedence: CODEX ||
            # CLAUDE || ZCODE beats the canary's payload cwd at base).
            "ZCODE_PROJECT_DIR": str(decoy),
            "CLAUDE_PROJECT_DIR": str(decoy),
            "CODEX_PROJECT_DIR": str(decoy),
            "ZMEM_PROJECT": str(decoy),
            "ZMEM_SESSION": "zmem-66351-decoy-sid",
            # Scratch pins per the C7 recipe (mirror the check's pins).
            "ZMEM_STORE": str(home / "scratch-store.sqlite"),
            "ZMEM_DATA": str(home),
            "ZMEM_MODELS_DIR": str(home / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "HOME": str(home),
            "USERPROFILE": str(home),
        })
        proc = subprocess.run(
            [sys.executable, str(CANARY), "--host", "claude", "--self-test",
             "--data-dir", str(d)],
            capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            timeout=360)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("verdict=pass", proc.stdout)
        # The markers must not divert the namespace: the seeded row grounds
        # in the canary's OWN fixture store, not any decoy path.
        self.assertNotIn("hostile-decoy", proc.stdout)


class ReadmeCanaryDocTest(unittest.TestCase):
    """AC5, strengthened pin: the canary is documented as the post-install
    verification step with its exit-code semantics (frozen check C5 pins the
    minimum; this pins the substance)."""

    def test_readme_documents_canary(self):
        text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("### Post-install canary", text)
        self.assertIn("scripts/host_canary.py", text)
        self.assertIn("--self-test", text)
        self.assertIn("--host", text)
        self.assertTrue(
            ("verdict=skip" in text) or ("host-binary-absent" in text),
            "README must document the skip semantics of the canary",
        )

    def test_negative_lane_is_structured_failure(self):
        """Issue #96 AC1/AC7 (docs): README and the detailed memory guide
        document the schema-valid structured fail semantics, the measured
        SHA/version values, the lane exit-code contract, and the nine exact
        artifact paths."""
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        skill = (REPO_ROOT / "skills" / "memory" / "references" /
                 "historical-overlay.md").read_text(encoding="utf-8")
        for lane in CANARY_LANES:
            artifact = "canary/%s.json" % lane
            self.assertIn(artifact, readme,
                          "README must document the exact artifact path %s"
                          % artifact)
        for needle in ("--lane", "--validate-result", "structured",
                       "scripts/canary-schema.json"):
            self.assertIn(needle, readme, "README missing %r" % needle)
        self.assertIn("structured", skill,
                      "historical overlay must document schema-valid fail results")
        self.assertIn("host_canary", skill)
        for needle in ("measured", "verdict"):
            self.assertIn(needle, readme,
                          "README must document measured verdict values")


if __name__ == "__main__":
    unittest.main()
