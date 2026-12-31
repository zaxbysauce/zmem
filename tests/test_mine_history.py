"""Tests for `store.py mine-history` cold-start bootstrap mining (issue #48).

Covers:
  - corrections.py error classification + cross-session aggregation
    (TOOL_ERROR_EXCLUDE_PATTERNS, PROJECT_SPECIFIC_ERROR_PATTERNS,
    classify_error_type, aggregate_errors with review_priority mapping).
  - history_mining.py discovery/folder-encoding/dedup/queue-synthesis.
  - store.py `mine-history` CLI via subprocess: merged report counts,
    missing-root clean exit, non-CC skip, --queue idempotency, store-untouched.

Run: python tests/test_mine_history.py   (no pytest required — repo convention)
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PYTHON = sys.executable

# Pin every store path before the in-process store shim is imported. Without
# this module-level isolation, STORE_PATH freezes to the operator's live store
# and a later helper that calls connect() can migrate or mutate it.
_MODULE_DATA = tempfile.mkdtemp(prefix="zmem-mine-history-module-")
os.environ["ZMEM_STORE"] = str(Path(_MODULE_DATA) / "store.sqlite")
os.environ["ZMEM_DATA"] = _MODULE_DATA
os.environ["ZMEM_MODELS_DIR"] = str(Path(_MODULE_DATA) / "missing-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
atexit.register(shutil.rmtree, _MODULE_DATA, True)


def _load(module_file, modname):
    import importlib.util
    spec = importlib.util.spec_from_file_location(modname, module_file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sys.path.insert(0, str(SCRIPTS_DIR))
store_mod = _load(STORE_PY, "zmem_store_minetest")
import correction_queue as cq  # noqa: E402
import corrections as cmod  # noqa: E402
import history_mining as hm  # noqa: E402
import capture_quality as capture_quality  # noqa: E402
import storelib.mine as mine_mod  # noqa: E402

OPENCODE_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "opencode"


# ---------------------------------------------------------------------------
# CC transcript fixture builders (mirror test_corrections.py)
# ---------------------------------------------------------------------------
def _assistant_tool_use(tid, name="Bash"):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tid, "name": name, "input": {}}]}}


def _tool_result(tid, content, is_error=True):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "content": content, "is_error": is_error, "tool_use_id": tid}]}}


def _user_text(text):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "text", "text": text}]}}


def _write_jsonl(path, records):
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _cc_env(data):
    e = dict(os.environ)
    e["ZMEM_DATA"] = data
    e.pop("ZMEM_STORE", None)
    return e


# ===========================================================================
# corrections.py — classify_error_type / aggregate_errors
# ===========================================================================
class TestClassifyErrorType(unittest.TestCase):
    def test_connection_refused(self):
        t, g = cmod.classify_error_type("Error: connect ECONNREFUSED 127.0.0.1:5432")
        self.assertEqual(t, "connection_refused")
        self.assertIn("Check .env for service URLs", g)

    def test_exclude_noise_never_candidate(self):
        for txt in ["File has not been read yet",
                    "InputValidationError: bad thing",
                    "Request exceeds maximum allowed tokens",
                    "bash: unexpected EOF while looking for matching `'",
                    "EISDIR: illegal operation on a directory"]:
            with self.subTest(txt=txt):
                self.assertEqual(cmod.classify_error_type(txt), (None, None))

    def test_rejection_text_never_error(self):
        # "The user doesn't want to proceed" is in the exclude list (belt-and-suspenders
        # on top of _failures_from_transcript's split).
        self.assertEqual(
            cmod.classify_error_type("The user doesn't want to proceed. user said: no"),
            (None, None))

    def test_unknown_maps_none(self):
        self.assertEqual(cmod.classify_error_type("some totally unknown anomaly"), (None, None))

    def test_module_not_found(self):
        t, g = cmod.classify_error_type("ModuleNotFoundError: No module named 'foo'")
        self.assertEqual(t, "module_not_found")
        self.assertTrue(g)

    def test_module_not_found_takes_precedence_over_service_name(self):
        # A missing module whose NAME is a service (supabase/postgres/redis) must
        # classify as the import error, not the service-.env guideline (PRR-008:
        # module_not_found is matched before the service-name patterns).
        for txt in ["ModuleNotFoundError: No module named 'supabase'",
                    "Cannot find module 'redis'",
                    "ModuleNotFoundError: No module named 'psycopg2' (postgres driver)"]:
            with self.subTest(txt=txt):
                t, g = cmod.classify_error_type(txt)
                self.assertEqual(t, "module_not_found")
                self.assertIn("import paths", g)

    def test_venv_missing_via_no_such_file(self):
        # "No such file or directory: '.venv/...'" must classify as venv_not_found
        # (PRR-008 broadened the venv regex to cover this shell wording).
        t, g = cmod.classify_error_type(
            "bash: .venv/bin/activate: No such file or directory")
        self.assertEqual(t, "venv_not_found")
        self.assertTrue(g)

    def test_permission_denied_windows_words(self):
        # Windows "Access is denied." must classify as permission_denied (PRR-008).
        t, g = cmod.classify_error_type("Access is denied.")
        self.assertEqual(t, "permission_denied")
        self.assertTrue(g)

    def test_empty_safe(self):
        self.assertEqual(cmod.classify_error_type(""), (None, None))
        self.assertEqual(cmod.classify_error_type(None), (None, None))


class TestAggregateErrors(unittest.TestCase):
    def _err(self, etype, content, folder="p", guideline=None):
        return {"error_type": etype, "content": content, "project_folder": folder,
                "suggested_guideline": guideline}

    def test_below_threshold_dropped(self):
        agg = cmod.aggregate_errors([self._err("connection_refused", "x")], min_occurrences=2)
        self.assertEqual(agg, [])

    def test_priority_mapping(self):
        cases = [(2, 0.70), (3, 0.85), (4, 0.85), (5, 0.90), (9, 0.90)]
        for n, exp in cases:
            errs = [self._err("connection_refused", "refused %d" % i) for i in range(n)]
            agg = cmod.aggregate_errors(errs, min_occurrences=2)
            self.assertEqual(len(agg), 1)
            self.assertEqual(agg[0]["count"], n)
            self.assertAlmostEqual(agg[0]["review_priority"], exp, places=2)

    def test_sample_count_and_truncation(self):
        big = "E" * 5000
        errs = [self._err("connection_refused", big)] * 7
        agg = cmod.aggregate_errors(errs, min_occurrences=2)
        self.assertEqual(agg[0]["count"], 7)
        self.assertEqual(len(agg[0]["sample_errors"]), 3)
        for s in agg[0]["sample_errors"]:
            self.assertLessEqual(len(s), 200)
            self.assertTrue(s.endswith("E" * 200))

    def test_grouped_by_project_folder(self):
        errs = ([self._err("connection_refused", "x", folder="a")] * 3 +
                [self._err("connection_refused", "y", folder="b")] * 2)
        agg = cmod.aggregate_errors(errs, min_occurrences=2)
        self.assertEqual(len(agg), 2)
        folders = {e["project_folder"] for e in agg}
        self.assertEqual(folders, {"a", "b"})

    def test_sorted_by_count_desc(self):
        errs = ([self._err("redis_error", "redis down", folder="a")] * 2 +
                [self._err("connection_refused", "refused", folder="a")] * 4)
        agg = cmod.aggregate_errors(errs, min_occurrences=2)
        self.assertEqual([e["count"] for e in agg], [4, 2])

    def test_suggested_guideline_carried(self):
        errs = [self._err("port_in_use", "EADDRINUSE", guideline="Check service")] * 3
        agg = cmod.aggregate_errors(errs, min_occurrences=2)
        self.assertEqual(agg[0]["suggested_guideline"], "Check service")


# ===========================================================================
# history_mining.py — pure discovery/encoding/dedup
# ===========================================================================
class TestEncodeProjectFolder(unittest.TestCase):
    def test_encoding(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            folder = hm.encode_project_folder(str(p))
            self.assertTrue(folder.startswith("-"))
            self.assertNotIn("/", folder)
            self.assertNotIn("\\", folder)

    def test_candidates_underscore_hyphen(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / "feature-x"
            base.mkdir()
            cands = hm.project_folder_candidates(str(base))
            canonical = hm.encode_project_folder(str(base))
            self.assertIn(canonical, cands)
            # lossy underscore-variant of the trailing basename is offered too
            variant = canonical[: -len("feature-x")] + "feature_x"
            self.assertIn(variant, cands)

    def test_candidates_include_creatable_form(self):
        # an on-disk folder can never contain ':' (Windows drive), so the
        # candidate set must include a colon-free form that is actually
        # creatable on disk (portable across POSIX and Windows CI).
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / "feature-x"
            base.mkdir()
            cands = hm.project_folder_candidates(str(base))
            self.assertIn(hm.encode_project_folder(str(base)), cands)
            self.assertTrue(any(":" not in c for c in cands))

    def test_cc_windows_variant_maps_drive_colon(self):
        # CC's real Windows folder form: drive colon -> '-', leading dash dropped.
        # Pure string transform (no filesystem resolve) so it is portable across CI.
        self.assertEqual(hm._cc_windows_variant("-E:-ZCode-zmem"), "E--ZCode-zmem")
        self.assertEqual(hm._cc_windows_variant("-C:-Users-Brett-Claude"), "C--Users-Brett-Claude")
        self.assertIsNone(hm._cc_windows_variant("-home-user-app"))  # no drive colon

    def test_scoped_discovery_matches_hand_written_windows_folder(self):
        # NON-CIRCULAR Windows regression: the on-disk folder uses the real-world
        # CC Windows form (drive colon -> '-', no leading dash), NOT a folder name
        # derived from project_folder_candidates. We inject the candidate list so
        # the assertion tests DISCOVERY against the hand-written form.
        with tempfile.TemporaryDirectory() as dtx:
            root = Path(dtx)
            ondisk = "E--ZCode-zmem"  # hand-written real CC Windows folder name
            (root / ondisk).mkdir()
            _write_jsonl(root / ondisk / "s.jsonl", [_user_text("x")])
            cands = [hm._cc_windows_variant("-E:-ZCode-zmem"), "-home-user-app"]
            self.assertIsNotNone(cands[0])
            with mock.patch.object(hm, "project_folder_candidates", return_value=cands):
                files, _ = hm.discover_transcripts(root, project_dir="ignored")
            self.assertEqual({f.parent.name for f, _ in files}, {ondisk})


class TestDiscoverTranscripts(unittest.TestCase):
    def _root(self):
        root = Path(tempfile.mkdtemp())
        proj = root / "proj_demo"
        proj.mkdir()
        # two session files + one agent file
        a = proj / "session.jsonl"
        ag = proj / "agent-123.jsonl"
        _write_jsonl(a, [_user_text("hello")])
        _write_jsonl(ag, [_user_text("hi from agent")])
        return root, proj, a, ag

    def test_all_projects_finds_agent_and_session(self):
        root, proj, a, ag = self._root()
        files, missing = hm.discover_transcripts(root, all_projects=True)
        self.assertFalse(missing)
        names = {f.name for f, _ in files}
        self.assertIn("session.jsonl", names)
        self.assertIn("agent-123.jsonl", names)

    def test_days_mtime_filter(self):
        root, proj, a, ag = self._root()
        import time
        old = os.path.join(proj, "old.jsonl")
        _write_transcript_old(old)
        files, _ = hm.discover_transcripts(root, all_projects=True, days=1)
        self.assertNotIn("old.jsonl", {f.name for f, _ in files})
        files_all, _ = hm.discover_transcripts(root, all_projects=True, days=None)
        self.assertIn("old.jsonl", {f.name for f, _ in files_all})

    def test_missing_root(self):
        files, missing = hm.discover_transcripts(Path(tempfile.mkdtemp()) / "absent",
                                                 all_projects=True)
        self.assertTrue(missing)
        self.assertEqual(files, [])

    def test_scoped_to_current_project_folder(self):
        # Realistic: the on-disk folder carries an ENCODED candidate name; the
        # first creatable candidate (canonical or a lossy/sanitized alternate)
        # is what discovery must resolve to, and other projects must be excluded.
        with tempfile.TemporaryDirectory() as dreal:
            with tempfile.TemporaryDirectory() as dtx:
                real = Path(dreal) / "feature-x"
                real.mkdir()
                root = Path(dtx)
                cand = None
                for c in hm.project_folder_candidates(str(real)):
                    try:
                        (root / c).mkdir()
                        cand = c
                        break
                    except OSError:
                        continue
                self.assertIsNotNone(cand)
                _write_jsonl(root / cand / "s.jsonl", [_user_text("x")])
                other = root / "proj_other"
                other.mkdir()
                _write_jsonl(other / "s.jsonl", [_user_text("y")])
                files, _ = hm.discover_transcripts(root, project_dir=str(real))
                self.assertIn(cand, {f.parent.name for f, _ in files})


def _write_transcript_old(path):
    old_ts = time.time() - 10 * 86400
    _write_jsonl(path, [_user_text("stale")])
    os.utime(path, (old_ts, old_ts))


class TestIsCcTranscript(unittest.TestCase):
    def test_valid_cc_true(self):
        p = Path(tempfile.mkdtemp()) / "t.jsonl"
        _write_jsonl(p, [_user_text("hi"), _assistant_tool_use("t1")])
        self.assertTrue(hm.is_cc_transcript(p))

    def test_foreign_schema_false(self):
        p = Path(tempfile.mkdtemp()) / "f.jsonl"
        with open(p, "w", encoding="utf-8") as f:
            f.write(json.dumps({"tool": "Shell", "result": {"errors": ["x"]}}) + "\n")
        self.assertFalse(hm.is_cc_transcript(p))

    def test_empty_false(self):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        os.close(fd)
        self.assertFalse(hm.is_cc_transcript(path))
        os.unlink(path)

    def test_ismeta_only_still_valid_cc_schema(self):
        # type=user but isMeta:true is real CC schema -> counted as SCANNED
        # (extract_user_messages filters it to zero candidates, but it's not a
        # foreign/malformed file to skip).
        p = Path(tempfile.mkdtemp()) / "meta.jsonl"
        _write_jsonl(p, [{"type": "user", "isMeta": True, "message": {"role": "user", "content": ""}}])
        self.assertTrue(hm.is_cc_transcript(p))

    def test_missing_false(self):
        self.assertFalse(hm.is_cc_transcript(Path(tempfile.mkdtemp()) / "gone.jsonl"))


class TestDedupeCorrections(unittest.TestCase):
    def _c(self, message, folder="p", ts="2026-01-01T00:00:00Z"):
        return {"message": message, "project_folder": folder, "timestamp": ts}

    def test_exact_duplicate_occurrences(self):
        items = [self._c("no, use uv not pip"),
                 self._c("no, use uv not pip")]
        out = hm.dedupe_corrections(items)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["occurrences"], 2)

    def test_near_identical_case_ws_punct_collapse_keep_most_recent(self):
        items = [self._c("No, use uv, not pip.", ts="2026-01-02T00:00:00Z"),
                 self._c("no use uv not pip", ts="2026-01-01T00:00:00Z")]
        out = hm.dedupe_corrections(items)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["occurrences"], 2)
        # most recent (later timestamp) message kept
        self.assertEqual(out[0]["message"], "No, use uv, not pip.")

    def test_distinct_trailing_token_kept(self):
        # "use foo not bar" vs "use foo not baz" differ semantically -> BOTH kept
        items = [self._c("no, use foo not bar"),
                 self._c("no, use foo not baz")]
        out = hm.dedupe_corrections(items)
        self.assertEqual(len(out), 2)

    def test_differs_by_content_kept(self):
        out = hm.dedupe_corrections([self._c("no, use uv"), self._c("don't refactor unrelated code")])
        self.assertEqual(len(out), 2)

    def test_cross_project_same_message_kept(self):
        # Identical wording in TWO DIFFERENT projects must stay two candidates
        # (their provenance is not collapsed away), matching the project-scoped
        # queue dedup_key (PRR-002).
        out = hm.dedupe_corrections([
            self._c("no, use uv not pip", folder="proj_a"),
            self._c("no, use uv not pip", folder="proj_b")])
        self.assertEqual(len(out), 2)
        self.assertEqual({o["project_folder"] for o in out}, {"proj_a", "proj_b"})
        self.assertEqual(out[0]["occurrences"], 1)
        self.assertEqual(out[1]["occurrences"], 1)


# ===========================================================================
# store.py mine-history CLI (subprocess)
# ===========================================================================
class TestMineHistorySubcommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "transcripts")
        os.makedirs(self.root)
        self.proj = os.path.join(self.root, "proj_foo")
        os.makedirs(self.proj)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_fixture(self):
        # 3 sessions in project proj_foo: corrections + rejections + repeated errors
        p = self.proj
        # session a: 2 ECONNREFUSED + correction "no, use uv not pip"
        _write_jsonl(os.path.join(p, "a.jsonl"), [
            _assistant_tool_use("t1"), _tool_result("t1", "Error: connect ECONNREFUSED 127.0.0.1:5432"),
            _assistant_tool_use("t2"), _tool_result("t2", "Error: connect ECONNREFUSED 127.0.0.1:5432"),
            _user_text("no, use uv not pip"),
        ])
        # session b: 2 ECONNREFUSED + rejection
        _write_jsonl(os.path.join(p, "b.jsonl"), [
            _assistant_tool_use("t3"), _tool_result("t3", "connect ECONNREFUSED"),
            _assistant_tool_use("t4"), _tool_result("t4", "connect ECONNREFUSED"),
            _assistant_tool_use("t5"),
            _tool_result("t5", "The user doesn't want to proceed. user said: don't touch deploy", is_error=True),
        ])
        # session c: 1 more ECONNREFUSED -> totals 5 => review_priority 0.9
        _write_jsonl(os.path.join(p, "c.jsonl"), [
            _assistant_tool_use("t6"), _tool_result("t6", "ECONNREFUSED Connection refused"),
        ])
        # duplicate correction in a second file -> occurrence count 2
        _write_jsonl(os.path.join(p, "d.jsonl"), [_user_text("no, use uv not pip")])
        # Archive records carry the originating working directory, as real
        # Claude transcripts do; --queue must resolve this project, not the
        # directory from which the mining command happens to run.
        for name in ("a.jsonl", "b.jsonl", "c.jsonl", "d.jsonl"):
            path = Path(p) / name
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            for row in rows:
                row["cwd"] = p
            _write_jsonl(str(path), rows)
        # foreign, non-CC schema -> skipped
        with open(os.path.join(p, "foreign.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"tool": "Shell", "result": {"errors": ["x"]}}) + "\n")

    def _env(self, data=None):
        return _cc_env(data or self.tmp)

    def _run(self, env, *args):
        return subprocess.run([PYTHON, str(STORE_PY), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_missing_transcript_dir_clean_exit(self):
        data = tempfile.mkdtemp()
        try:
            r = self._run(self._env(data), "mine-history",
                          "--transcript-dir", os.path.join(data, "nope"), "--json")
            self.assertEqual(r.returncode, 1)
            self.assertNotIn("Traceback", r.stderr)
            self.assertIn("error", json.loads(r.stdout))
        finally:
            shutil.rmtree(data, ignore_errors=True)

    def test_merged_report_counts(self):
        self._write_fixture()
        r = self._run(self._env(), "mine-history", "--transcript-dir", self.root,
                      "--all-projects", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = json.loads(r.stdout)
        self.assertEqual(rep["scanned"]["files"], 5)     # a,b,c,d + foreign
        self.assertEqual(rep["scanned"]["skipped"], 1)   # foreign
        # correction deduped across files: "no, use uv not pip" appears in a.jsonl + d.jsonl
        self.assertEqual(len(rep["corrections"]), 1)
        self.assertEqual(rep["corrections"][0]["occurrences"], 2)
        # rejections with reason
        self.assertEqual(len(rep["rejections"]), 1)
        self.assertIn("deploy", rep["rejections"][0]["reason"])
        self.assertEqual(rep["rejections"][0]["project_folder"], "proj_foo")
        # error pattern: 5x connection_refused -> priority 0.9
        self.assertEqual(len(rep["error_patterns"]), 1)
        ep = rep["error_patterns"][0]
        self.assertEqual(ep["error_type"], "connection_refused")
        self.assertEqual(ep["count"], 5)
        self.assertAlmostEqual(ep["review_priority"], 0.9, places=2)
        self.assertIn("Check .env for service URLs", ep["suggested_guideline"])

    def test_store_never_created_or_touched(self):
        self._write_fixture()
        store_path = os.path.join(self.tmp, "store.sqlite")
        original = b"SENTINEL-STORE-BYTES"
        with open(store_path, "wb") as f:
            f.write(original)
        env = dict(self._env())
        env["ZMEM_STORE"] = store_path
        r = self._run(env, "mine-history", "--transcript-dir", self.root,
                      "--all-projects", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(store_path, "rb") as f:
            self.assertEqual(f.read(), original)
        # mine-history never creates a store via the data-dir resolution path
        # (ZMEM_STORE was popped in _env, but we overrode it explicitly above);
        # confirm the command left the sentinel file byte-identical = no write.

    def test_report_only_creates_no_queue_file(self):
        self._write_fixture()
        r = self._run(self._env(), "mine-history", "--transcript-dir", self.root,
                      "--all-projects", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        queue_dir = os.path.join(self.tmp, "queue")
        self.assertFalse(os.path.exists(queue_dir) and
                         list(Path(queue_dir).glob("*.json")))
        self.assertFalse((Path(self.tmp) / "history-checkpoints").exists(),
                         "report-only mining must never advance progress")
        self.assertFalse((Path(self.root) / "history-checkpoints").exists(),
                         "transcript roots never own progress state")

    def test_queue_mode_writes_valid_items_and_is_idempotent(self):
        self._write_fixture()
        env = self._env()
        r1 = self._run(env, "mine-history", "--transcript-dir", self.root,
                       "--all-projects", "--queue")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        queue_dir = Path(self.tmp) / "queue"
        qfiles = list(queue_dir.glob("*.json"))
        self.assertEqual(len(qfiles), 1)
        items = json.loads(qfiles[0].read_text(encoding="utf-8"))
        self.assertEqual(len(items), 2)  # 1 correction + 1 error_pattern
        kinds = {it["kind"] for it in items}
        self.assertEqual(kinds, {"correction", "error_pattern"})
        for it in items:
            self.assertEqual(it["source"], "history-mine")
            self.assertIn("dedup_key", it)
        ep = next(it for it in items if it["kind"] == "error_pattern")
        self.assertAlmostEqual(ep["review_priority"], 0.9, places=2)
        self.assertEqual(ep["confidence"], 0.6)  # honest floor, not review_priority
        self.assertEqual(ep["error_type"], "connection_refused")
        # second run is idempotent: nothing new appended
        r2 = self._run(env, "mine-history", "--transcript-dir", self.root,
                       "--all-projects", "--queue")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        items2 = json.loads(qfiles[0].read_text(encoding="utf-8"))
        self.assertEqual(len(items2), 2)
        self.assertIn("no new candidates", r2.stdout)
        checkpoints = list((Path(self.tmp) / "history-checkpoints").glob("*.json"))
        self.assertEqual(len(checkpoints), 4)
        self.assertFalse((Path(self.root) / "history-checkpoints").exists())

    def test_queue_skips_bad_origin_but_keeps_valid_project_progress(self):
        self._write_fixture()
        bad_folder = Path(self.root) / "proj_bad"
        bad_folder.mkdir()
        missing_cwd = Path(self.tmp) / "deleted-worktree"
        _write_jsonl(str(bad_folder / "bad.jsonl"), [
            dict(_user_text("No, use uv not pip"), cwd=str(missing_cwd)),
        ])

        result = self._run(self._env(), "mine-history", "--transcript-dir",
                           self.root, "--all-projects", "--queue")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("proj_bad", result.stderr)
        self.assertIn("checkpoint was not advanced", result.stderr)
        queue_files = list((Path(self.tmp) / "queue").glob("*.json"))
        self.assertEqual(len(queue_files), 1)
        checkpoint_files = list((Path(self.tmp) / "history-checkpoints").glob("*.json"))
        self.assertEqual(len(checkpoint_files), 4)

    def test_queue_skips_ambiguous_folder_and_keeps_its_checkpoints(self):
        self._write_fixture()
        conflicted = Path(self.root) / "proj_conflicted"
        conflicted.mkdir()
        cwd_a = Path(self.tmp) / "origin-a"
        cwd_b = Path(self.tmp) / "origin-b"
        cwd_a.mkdir()
        cwd_b.mkdir()
        transcript_a = conflicted / "ambiguous-a.jsonl"
        transcript_b = conflicted / "ambiguous-b.jsonl"
        _write_jsonl(str(transcript_a), [
            dict(_user_text("No, use uv instead of pip"), cwd=str(cwd_a)),
        ])
        _write_jsonl(str(transcript_b), [
            dict(_user_text("No, use pytest instead of unittest"), cwd=str(cwd_b)),
        ])

        resolver = mock.Mock(side_effect={
            str(self.proj): "namespace:good",
            str(cwd_a): "namespace:origin-a",
            str(cwd_b): "namespace:origin-b",
        }.__getitem__)
        host = mock.Mock(resolve_namespace=resolver)
        globals_ = store_mod.cmd_mine_history.__globals__
        with mock.patch.dict(os.environ, self._env()), \
                mock.patch.dict(globals_, {"_host": host}), \
                mock.patch.object(hm, "write_suffix_checkpoint") as write_checkpoint:
            rc = store_mod.cmd_mine_history(
                transcript_dir=self.root, all_projects=True, days=None,
                min_count=2, limit=None, queue=True, as_json=True)

        self.assertEqual(rc, 0)
        self.assertEqual(resolver.call_count, 3)
        queued = cq.load_queue("namespace:good")
        self.assertTrue(queued)
        queued_messages = [str(item.get("message", "")) for item in queued]
        self.assertFalse(any("No, use uv instead of pip" in message
                             for message in queued_messages))
        self.assertFalse(any("No, use pytest instead of unittest" in message
                             for message in queued_messages))
        self.assertFalse(cq.load_queue("namespace:origin-a"))
        self.assertFalse(cq.load_queue("namespace:origin-b"))
        written_paths = {Path(call.args[1]) for call in write_checkpoint.call_args_list}
        self.assertEqual(written_paths, {
            Path(self.proj) / "a.jsonl", Path(self.proj) / "b.jsonl",
            Path(self.proj) / "c.jsonl", Path(self.proj) / "d.jsonl",
        })
        self.assertNotIn(transcript_a, written_paths)
        self.assertNotIn(transcript_b, written_paths)

    def test_failed_queue_keeps_checkpoint(self):
        self._write_fixture()
        refusal = mock.Mock(return_value=2)
        with mock.patch.dict(store_mod.cmd_mine_history.__globals__, {"_queue_mined": refusal}), \
                mock.patch.object(hm, "write_suffix_checkpoint") as write:
            rc = store_mod.cmd_mine_history(
                transcript_dir=self.root, all_projects=True, days=None,
                min_count=2, limit=None, queue=True, as_json=True)
        self.assertEqual(rc, 2)
        refusal.assert_called_once()
        write.assert_not_called()
        self.assertFalse((Path(self.tmp) / "history-checkpoints").exists())
        self.assertFalse((Path(self.root) / "history-checkpoints").exists())

    def test_interrupted_queue_run_frees_the_run_lock(self):
        self._write_fixture()
        root = Path(self.tmp) / "lock-root"
        globals_ = store_mod.cmd_mine_history.__globals__
        for error in KeyboardInterrupt, RuntimeError:
            with self.subTest(error=error.__name__), \
                    mock.patch.object(globals_["_schema"], "STORE_PATH",
                                      root / "store.sqlite"), \
                    mock.patch.dict(globals_, {
                        "_queue_mined": mock.Mock(side_effect=error)}):
                with self.assertRaises(error):
                    store_mod.cmd_mine_history(
                        transcript_dir=self.root, all_projects=True, days=None,
                        min_count=2, limit=None, queue=True, as_json=True)
                lock = hm.acquire_run_lock(root, timeout=0)
                self.assertIsNotNone(lock, "the run lock was not freed")
                hm.release_run_lock(lock)

    def test_split_transcript_and_data_roots_place_and_sweep_checkpoints(self):
        self._write_fixture()
        data_dir = Path(self.tmp) / "store-data"
        data_dir.mkdir()
        fake_home = Path(self.tmp) / "fake-home"
        fake_home.mkdir()
        env = self._env(str(data_dir))
        env["HOME"] = str(fake_home)
        env["USERPROFILE"] = str(fake_home)
        queued = self._run(
            env, "mine-history", "--transcript-dir", self.root,
            "--all-projects", "--queue")
        self.assertEqual(queued.returncode, 0, queued.stderr)

        checkpoint_dir = data_dir / "history-checkpoints"
        checkpoints = list(checkpoint_dir.glob("*.json"))
        self.assertEqual(len(checkpoints), 4)
        self.assertFalse((Path(self.root) / "history-checkpoints").exists(),
                         "checkpoint state must not leak into transcript storage")

        stale = checkpoints[0]
        stale_time = time.time() - 8 * 86400
        os.utime(stale, (stale_time, stale_time))
        swept = self._run(
            env, "sweep", "--max-age-days", "7")
        self.assertEqual(swept.returncode, 0, swept.stderr)
        self.assertFalse(stale.exists(),
                         "sweep must reap history state from the store data dir")
        self.assertEqual(len(list(checkpoint_dir.glob("*.json"))), 3)

    def test_fence_is_removed_before_projection(self):
        fenced = (
            "no, use uv "
            "<<<ZMEM_UNTRUSTED_FENCE>>>secret recalled text"
            "<<<END_ZMEM_UNTRUSTED_FENCE>>> not pip"
        )
        _write_jsonl(Path(self.proj) / "fenced.jsonl", [{**_user_text(fenced), "cwd": self.proj}])
        r = self._run(self._env(), "mine-history", "--transcript-dir", self.root,
                      "--all-projects", "--queue")
        self.assertEqual(r.returncode, 0, r.stderr)
        qfiles = list((Path(self.tmp) / "queue").glob("*.json"))
        self.assertEqual(len(qfiles), 1)
        items = json.loads(qfiles[0].read_text(encoding="utf-8"))
        self.assertEqual(len(items), 1)
        self.assertNotIn("secret recalled text", items[0]["message"])
        self.assertNotIn("<<<ZMEM_", items[0]["message"])


    def test_limit_zero_emits_no_corrections_negative_rejected(self):
        self._write_fixture()
        env = self._env()
        r0 = self._run(env, "mine-history", "--transcript-dir", self.root,
                       "--all-projects", "--limit", "0", "--json")
        self.assertEqual(r0.returncode, 0, r0.stderr)
        rep0 = json.loads(r0.stdout)
        self.assertEqual(rep0["corrections"], [])       # 0 is explicit, not "all"
        self.assertEqual(len(rep0["error_patterns"]), 1)  # --limit caps corrections only
        rneg = self._run(env, "mine-history", "--transcript-dir", self.root,
                         "--all-projects", "--limit", "-1", "--json")
        self.assertEqual(rneg.returncode, 2)             # negatives rejected by argparse

    def test_queue_json_stdout_is_pure_json(self):
        # `--queue --json` must keep stdout a parseable JSON report; the human
        # queue summary routes to stderr so json.loads never fails (PRR-004).
        self._write_fixture()
        r = self._run(self._env(), "mine-history", "--transcript-dir", self.root,
                      "--all-projects", "--queue", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        parsed = json.loads(r.stdout)  # raises if any human line leaked to stdout
        self.assertIn("corrections", parsed)
        self.assertIn("queued", r.stderr)  # human queue summary on stderr

    def test_error_pattern_sample_redaction_in_json_report(self):
        # A secret embedded in a repeated failing command is redacted in the
        # --json report's sample_errors and flags the pattern (PRR-001).
        fake_key = "AKIA" + "ABCDEFGHIJKLMNOP"
        body = ("Error: connect ECONNREFUSED 127.0.0.1:5432 using api_key=%s"
                % fake_key)
        for name in ("s1.jsonl", "s2.jsonl"):
            _write_jsonl(os.path.join(self.proj, name), [
                _assistant_tool_use(name + "-t"), _tool_result(name + "-t", body)])
        env = dict(self._env(), ZMEM_CAPTURE_MODE="auto")
        r = self._run(env, "mine-history", "--transcript-dir", self.root,
                      "--all-projects", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        eps = json.loads(r.stdout)["error_patterns"]
        self.assertEqual(len(eps), 1)
        ep = eps[0]
        self.assertEqual(ep["error_type"], "connection_refused")
        self.assertTrue(ep.get("secret_warning"))
        for s in ep["sample_errors"]:
            self.assertNotIn(fake_key, s)
            self.assertIn("REDACTED_SECRET", s)

# ===========================================================================
# build_mined_items — (dependency-injected) queue synthesis details
# ===========================================================================
class TestQueueModuleMissing(unittest.TestCase):
    def test_queue_module_missing_is_clean_error_not_crash(self):
        # If the #47 queue module can't be imported, --queue must fail open to a
        # non-zero rc with a clean message, never raise/traceback. Setting
        # sys.modules['correction_queue']=None makes `import correction_queue`
        # raise ImportError (Python treats a None entry as an unavailable module).
        report = {"corrections": [], "error_patterns": [], "rejections": []}
        saved = sys.modules.get("correction_queue")
        try:
            with mock.patch.dict(sys.modules, {"correction_queue": None}):
                rc = store_mod._queue_mined(report, host="cli", namespace="project:test")
        finally:
            if saved is not None:
                sys.modules["correction_queue"] = saved
        self.assertEqual(rc, 2)


class TestBuildMinedItems(unittest.TestCase):
    def test_messages_honor_occurrences(self):
        report = {"corrections": [
            {"message": "no, use uv not pip", "type": "auto", "patterns": "no,",
             "confidence": 0.9, "sentiment": "correction", "decay_days": 60,
             "project_folder": "proj_foo", "timestamp": "2026-01-01T00:00:00Z",
             "occurrences": 2},
        ], "error_patterns": [], "rejections": []}
        items = hm.build_mined_items(report, namespace="user:test", host="zcode")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["occurrences"], 2)
        self.assertEqual(items[0]["kind"], "correction")
        self.assertEqual(items[0]["source"], "history-mine")
        self.assertEqual(items[0]["namespace"], "user:test")
        self.assertEqual(items[0]["host"], "zcode")

    def test_error_pattern_item_carries_metadata(self):
        report = {"corrections": [], "error_patterns": [
            {"error_type": "connection_refused", "count": 5, "review_priority": 0.9,
             "suggested_guideline": "Check .env for service URLs - don't assume localhost",
             "sample_errors": ["refused"], "project_folder": "proj_foo"},
        ], "rejections": []}
        items = hm.build_mined_items(report, namespace="user:test")
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["kind"], "error_pattern")
        self.assertEqual(it["confidence"], 0.6)
        self.assertAlmostEqual(it["review_priority"], 0.9, places=2)
        self.assertEqual(it["error_type"], "connection_refused")
        self.assertIn("Check .env for service URLs", it["message"])

    def test_secret_redaction_in_mined_items(self):
        # Build the secret-looking token via concatenation so no verbatim
        # secret pattern appears in source (push-protection scan).
        fake_key = "AKIA" + "ABCDEFGHIJKLMNOP"
        corr = {"message": "use %s here the rest is plain" % ("api_key=" + fake_key),
                "type": "auto", "patterns": "no,", "confidence": 0.9,
                "sentiment": "correction", "decay_days": 60, "project_folder": "proj_foo",
                "timestamp": "2026-01-01T00:00:00Z", "occurrences": 1}
        report = {"corrections": [corr], "error_patterns": [], "rejections": []}
        # manual: original wording kept, secret_warning flagged (force the mode
        # explicitly — the process env must not dictate the branch).
        with mock.patch.dict(os.environ, {"ZMEM_CAPTURE_MODE": "manual"}):
            items = hm.build_mined_items(report, namespace="user:test")
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["secret_warning"])
        self.assertIn("api_key=", items[0]["message"])
        # auto: secret-like text redacted before it reaches the queue
        with mock.patch.dict(os.environ, {"ZMEM_CAPTURE_MODE": "auto"}):
            items2 = hm.build_mined_items(report, namespace="user:test")
        self.assertTrue(items2[0]["secret_warning"])
        self.assertIn("REDACTED_SECRET", items2[0]["message"])
        self.assertNotIn(fake_key, items2[0]["message"])

    def test_error_pattern_sample_redaction_per_capture_mode(self):
        # A secret embedded in a repeated failing command must reach the queue
        # redacted (auto) or verbatim+flagged (manual) — never raw (PRR-001).
        fake_key = "AKIA" + "ABCDEFGHIJKLMNOP"
        report = {"corrections": [], "rejections": [],
                  "error_patterns": [{
                      "error_type": "connection_refused", "count": 3,
                      "review_priority": 0.85,
                      "suggested_guideline": "Check .env for service URLs",
                      "project_folder": "proj_foo",
                      "sample_errors": ["connect ECONNREFUSED with api_key=%s" % fake_key]}]}
        with mock.patch.dict(os.environ, {"ZMEM_CAPTURE_MODE": "manual"}):
            m = hm.build_mined_items(report, namespace="user:test")[0]
        self.assertTrue(m["secret_warning"])
        self.assertIn(fake_key, m["sample_errors"][0])  # manual keeps verbatim
        with mock.patch.dict(os.environ, {"ZMEM_CAPTURE_MODE": "auto"}):
            a = hm.build_mined_items(report, namespace="user:test")[0]
        self.assertTrue(a["secret_warning"])
        self.assertNotIn(fake_key, a["sample_errors"][0])   # auto redacts
        self.assertIn("REDACTED_SECRET", a["sample_errors"][0])

    def test_error_pattern_secret_warning_propagates_from_flagged_report(self):
        # A caller that already redacted the samples (cmd_mine_history's
        # _redact_error_pattern_samples) and flagged the pattern must have that
        # flag propagated onto the queue item (PRR-001/006).
        report = {"corrections": [], "rejections": [],
                  "error_patterns": [{
                      "error_type": "connection_refused", "count": 2,
                      "review_priority": 0.7,
                      "suggested_guideline": "Check .env",
                      "project_folder": "proj_foo", "secret_warning": True,
                      "sample_errors": ["[REDACTED_SECRET] failed"]}]}
        it = hm.build_mined_items(report, namespace="user:test")[0]
        self.assertTrue(it["secret_warning"])


class TestQueueMinedAppendFailure(unittest.TestCase):
    def test_append_failure_reported_and_nonzero(self):
        # When append_queue returns False (a write was lost), the failure must be
        # tracked as FAILED (not folded into "already present") and returned as a
        # non-zero rc (PRR-005).
        report = {"corrections": [{
            "message": "no, use uv not pip", "type": "auto", "patterns": "no,",
            "confidence": 0.9, "sentiment": "correction", "decay_days": 60,
            "project_folder": "proj_foo", "timestamp": "2026-01-01T00:00:00Z",
            "occurrences": 1}], "error_patterns": [], "rejections": []}
        fake_cq = mock.MagicMock()
        fake_cq.load_queue.return_value = []
        fake_cq.append_queue.return_value = False
        fake_cq.normalize_capture_mode.return_value = "manual"
        fake_cq.redact_secret_like_text.return_value = ("no, use uv not pip", 0)
        fake_cq.SCHEMA_VERSION = 1
        fake_cq.now_iso.return_value = "2026-01-01T00:00:00Z"
        saved = sys.modules.get("correction_queue")
        try:
            with mock.patch.dict(sys.modules, {"correction_queue": fake_cq}):
                rc = store_mod._queue_mined(report, host="cli", namespace="project:test")
        finally:
            if saved is not None:
                sys.modules["correction_queue"] = saved
        self.assertEqual(rc, 2)
        self.assertEqual(fake_cq.append_queue.call_count, 1)


class HistorySuffixTest(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="zmem-history-suffix-")
        self.root = Path(self.tmp_obj.name)
        self.transcript = self.root / "session.jsonl"
        self.session = "00000000-0000-4000-8000-000000000001"

    def tearDown(self):
        self.tmp_obj.cleanup()

    def _write(self, *records):
        self.transcript.write_text(
            "".join(json.dumps(record, separators=(",", ":")) + "\n"
                    for record in records),
            encoding="utf-8",
        )

    def test_first_read_consumes_complete_fixture(self):
        self._write({"chunk_id": "1", "type": "user"},
                    {"chunk_id": "1", "type": "assistant"})
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        suffix, state = hm.mine_transcript_suffix(self.transcript, checkpoint)
        self.assertEqual(suffix, self.transcript.read_text(encoding="utf-8"))
        self.assertEqual(checkpoint["offset"], 0)
        self.assertEqual(state["offset"], self.transcript.stat().st_size)

    def test_malformed_mismatched_or_negative_checkpoint_resets(self):
        self._write({"chunk_id": "1", "type": "user"})
        _, _, filename = hm._checkpoint_identity(self.transcript, self.session)
        directory = self.root / "history-checkpoints"
        directory.mkdir()
        target = directory / filename
        fallback = hm._empty_checkpoint(self.transcript, self.session)
        for body in (
            "not-json\n",
            json.dumps(dict(fallback, session="other")) + "\n",
            json.dumps(dict(fallback, offset=-1)) + "\n",
        ):
            target.write_text(body, encoding="utf-8")
            self.assertEqual(
                hm.read_suffix_checkpoint(self.root, self.transcript, self.session),
                fallback,
            )

    def test_growing_file_returns_only_suffix(self):
        self._write({"chunk_id": "1", "text": "one"})
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        _, state = hm.mine_transcript_suffix(self.transcript, checkpoint)
        hm.write_suffix_checkpoint(
            self.root, self.transcript, self.session, state)
        appended = json.dumps(
            {"chunk_id": "1", "text": "two"}, separators=(",", ":")) + "\n"
        with self.transcript.open("a", encoding="utf-8", newline="") as handle:
            handle.write(appended)
        suffix, _ = hm.mine_transcript_suffix(
            self.transcript,
            hm.read_suffix_checkpoint(self.root, self.transcript, self.session),
        )
        self.assertEqual(suffix, appended)

    def test_failed_queue_keeps_checkpoint(self):
        self._write({"chunk_id": "1", "type": "user", "cwd": str(self.root), "message": {
            "content": "no, use uv not pip"}})
        _, _, filename = hm._checkpoint_identity(self.transcript, self.session)
        directory = self.root / "history-checkpoints"
        directory.mkdir()
        target = directory / filename
        original = b"existing-checkpoint-bytes\n"
        target.write_bytes(original)

        discovered = ([(self.transcript, "project:example")], False)
        refusal = mock.Mock(return_value=2)
        with mock.patch.object(hm, "discover_transcripts", return_value=discovered), \
                mock.patch.dict(store_mod.cmd_mine_history.__globals__, {"_queue_mined": refusal}), \
                mock.patch("storelib.mine._schema.STORE_PATH",
                           self.root / "store.sqlite"):
            rc = store_mod.cmd_mine_history(
                transcript_dir=str(self.root), all_projects=True, days=None,
                min_count=2, limit=None, queue=True, as_json=True)

        self.assertEqual(rc, 2)
        refusal.assert_called_once()
        self.assertEqual(target.read_bytes(), original)

    def test_shrink_resets_offset(self):
        self._write({"chunk_id": "1", "text": "one"},
                    {"chunk_id": "1", "text": "two"})
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        _, state = hm.mine_transcript_suffix(self.transcript, checkpoint)
        hm.write_suffix_checkpoint(
            self.root, self.transcript, self.session, state)
        self._write({"chunk_id": "1", "text": "new"})
        suffix, _ = hm.mine_transcript_suffix(
            self.transcript,
            hm.read_suffix_checkpoint(self.root, self.transcript, self.session),
        )
        self.assertEqual(suffix, self.transcript.read_text(encoding="utf-8"))

    def test_shrink_persists_reset_and_regrowth_is_incremental(self):
        self._write({"chunk_id": "1", "text": "old" * 200})
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        _, large_state = hm.mine_transcript_suffix(self.transcript, checkpoint)
        hm.write_suffix_checkpoint(
            self.root, self.transcript, self.session, large_state)

        self._write({"chunk_id": "1", "text": "new"})
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        suffix, shrunk_state = hm.mine_transcript_suffix(
            self.transcript, checkpoint)
        self.assertEqual(suffix, self.transcript.read_text(encoding="utf-8"))
        self.assertLess(shrunk_state["offset"], large_state["offset"])
        hm.write_suffix_checkpoint(
            self.root, self.transcript, self.session, shrunk_state)
        persisted = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        self.assertEqual(persisted["offset"], self.transcript.stat().st_size)
        self.assertEqual(persisted["prefix_sha256"], shrunk_state["prefix_sha256"])

        appended = json.dumps(
            {"chunk_id": "1", "text": "after"}, separators=(",", ":")) + "\n"
        with self.transcript.open("a", encoding="utf-8", newline="") as handle:
            handle.write(appended)
        suffix, _ = hm.mine_transcript_suffix(self.transcript, persisted)
        self.assertEqual(suffix, appended)

    def test_prefix_digest_mismatch_resets_offset(self):
        self._write({"chunk_id": "1", "text": "one"})
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        _, state = hm.mine_transcript_suffix(self.transcript, checkpoint)
        hm.write_suffix_checkpoint(
            self.root, self.transcript, self.session, state)
        original = self.transcript.read_bytes()
        self.transcript.write_bytes(original.replace(b"one", b"two"))
        suffix, _ = hm.mine_transcript_suffix(
            self.transcript,
            hm.read_suffix_checkpoint(self.root, self.transcript, self.session),
        )
        self.assertEqual(suffix, self.transcript.read_text(encoding="utf-8"))

    def test_compaction_chunk_resets_offset(self):
        self._write({"chunk_id": "1", "text": "old"})
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        _, state = hm.mine_transcript_suffix(self.transcript, checkpoint)
        hm.write_suffix_checkpoint(
            self.root, self.transcript, self.session, state)
        first_new = json.dumps(
            {"chunk_id": "2", "text": "new-a"}, separators=(",", ":")) + "\n"
        second_new = json.dumps(
            {"chunk_id": "2", "text": "new-b"}, separators=(",", ":")) + "\n"
        with self.transcript.open("a", encoding="utf-8", newline="") as handle:
            handle.write(first_new + second_new)
        suffix, next_state = hm.mine_transcript_suffix(
            self.transcript,
            hm.read_suffix_checkpoint(self.root, self.transcript, self.session),
        )
        self.assertEqual(suffix, first_new + second_new)
        self.assertEqual(next_state["chunk_id"], "2")

    def test_invalid_utf8_raises_without_advancing(self):
        self.transcript.write_bytes(b'{"chunk_id":"1"}\n\xff')
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        with self.assertRaises(UnicodeDecodeError):
            hm.mine_transcript_suffix(self.transcript, checkpoint)
        self.assertEqual(
            hm.read_suffix_checkpoint(self.root, self.transcript, self.session),
            checkpoint,
        )

    def test_fence_is_removed_before_projection(self):
        transcript = REPO_ROOT / "tests" / "fixtures" / "capture_transcript.jsonl"
        expected = REPO_ROOT / "tests" / "fixtures" / "capture_expected.json"
        records = []
        session = ""
        namespace = ""
        for line in transcript.read_text(encoding="utf-8").splitlines():
            raw = json.loads(line)
            session = raw["session"]
            namespace = raw["namespace"]
            descriptor = capture_quality.operation_descriptor(
                raw["tool"], raw["command"], raw["path"], raw["error_type"])
            records.append({
                "timestamp": raw["timestamp"],
                "tool": descriptor["tool"] if raw["status"] == "failure" else raw["tool"],
                "command": descriptor["command"],
                "path": raw["path"],
                "status": raw["status"],
                "error": descriptor["error"],
                "text": capture_quality.strip_zmem_fence(raw["text"]),
            })
        projected = (json.dumps(
            {"session": session, "namespace": namespace, "records": records},
            ensure_ascii=False, separators=(",", ":"),
        ) + "\n").encode("utf-8")
        self.assertEqual(projected, expected.read_bytes())

    def test_replace_failure_keeps_checkpoint_bytes(self):
        self._write({"chunk_id": "1", "text": "one"})
        checkpoint = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        _, first = hm.mine_transcript_suffix(self.transcript, checkpoint)
        hm.write_suffix_checkpoint(
            self.root, self.transcript, self.session, first)
        _, _, filename = hm._checkpoint_identity(self.transcript, self.session)
        target = self.root / "history-checkpoints" / filename
        before = target.read_bytes()
        later = dict(first, offset=first["offset"] + 1)
        with mock.patch.object(hm.os, "replace", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                hm.write_suffix_checkpoint(
                    self.root, self.transcript, self.session, later)
        self.assertEqual(target.read_bytes(), before)

    def test_concurrent_writers_keep_valid_furthest_progress(self):
        self._write({"chunk_id": "1", "text": "one"})
        base = hm.read_suffix_checkpoint(self.root, self.transcript, self.session)
        _, complete = hm.mine_transcript_suffix(self.transcript, base)
        shorter = dict(complete, offset=max(0, complete["offset"] - 1))
        errors = []

        def write(state):
            try:
                # Each writer is a run, and a run holds the run lock.
                lock = hm.acquire_run_lock(self.root)
                try:
                    hm.write_suffix_checkpoint(
                        self.root, self.transcript, self.session, state)
                finally:
                    hm.release_run_lock(lock)
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(state,))
                   for state in (shorter, complete)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        saved = hm.read_suffix_checkpoint(
            self.root, self.transcript, self.session)
        self.assertEqual(saved["offset"], complete["offset"])


class OpenCodeMineHistoryTest(unittest.TestCase):
    """Issue #66 (design step 5, plan R2 F1/F8): the canonical OpenCode Turn
    normalizer, the read-only mining adapter, dispatch precedence, and queue
    idempotence/provenance.

    The committed fixtures (session.jsonl / expected-turns.json and
    live-session.jsonl / expected-live-turns.json) are the byte-spec: the
    normalizer ported into storelib.mine must reproduce them exactly.
    Every store-facing arm pins the scratch env inside the test (never the
    operator store)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-mine-opencode-")
        self._patcher = mock.patch.dict(os.environ, {
            "ZMEM_STORE": os.path.join(self.tmp, "store.sqlite"),
            "ZMEM_DATA": self.tmp,
            "ZMEM_MODELS_DIR": os.path.join(self.tmp, "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        }, clear=False)
        self._patcher.start()
        os.environ.pop("ZMEM_OPENCODE_TRANSCRIPTS", None)

    def tearDown(self):
        self._patcher.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ------------------------------------------------------------

    def _fixture_records(self, name="session.jsonl"):
        text = (OPENCODE_FIXTURES / name).read_text(encoding="utf-8")
        return [json.loads(ln) for ln in text.splitlines() if ln.strip()]

    def _copy_fixture(self, dest_dir, name="session.jsonl"):
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / name
        shutil.copy2(OPENCODE_FIXTURES / name, target)
        return str(target)

    def _run_adapter(self, **kwargs):
        """Drive cmd_mine_history_adapters in-process, capturing both
        streams so the JSON arm's stdout stays parseable."""
        import io
        from contextlib import redirect_stdout, redirect_stderr
        out, err = io.StringIO(), io.StringIO()
        kwargs.setdefault("source", "opencode")
        kwargs.setdefault("queue", False)
        kwargs.setdefault("as_json", True)
        with redirect_stdout(out), redirect_stderr(err):
            rc = mine_mod.cmd_mine_history_adapters(**kwargs)
        return rc, out.getvalue(), err.getvalue()

    # -- the seven contract tests -------------------------------------------

    def test_source_dispatch_opencode(self):
        # (a) --transcript-dir drives the adapter directly.
        tdir = os.path.join(self.tmp, "direct")
        self._copy_fixture(tdir)
        rc, out, err = self._run_adapter(transcript_dir=tdir)
        self.assertEqual(rc, 0, err)
        rep = json.loads(out)
        self.assertEqual(rep["source"], "opencode")
        self.assertEqual(rep["count"], 1)
        cand = rep["candidates"][0]
        self.assertEqual(cand["type"], "explicit")
        self.assertEqual(cand["source"], "opencode-session:session.jsonl")
        self.assertIn("dedup_key", cand)

        # (b) precedence: ZMEM_OPENCODE_TRANSCRIPTS wins with no flag.
        os.environ["ZMEM_OPENCODE_TRANSCRIPTS"] = os.path.join(
            self.tmp, "envknob")
        self._copy_fixture(os.environ["ZMEM_OPENCODE_TRANSCRIPTS"])
        rc, out, err = self._run_adapter(transcript_dir="")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["count"], 1)

        # (c) default: <ZMEM_DATA>/transcripts/opencode.
        os.environ.pop("ZMEM_OPENCODE_TRANSCRIPTS", None)
        self._copy_fixture(os.path.join(self.tmp, "transcripts", "opencode"))
        rc, out, err = self._run_adapter(transcript_dir="")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["count"], 1)

        # (d) a non-directory override is a clean exit 1 with a stderr
        # diagnostic, never a traceback (issue #66 design step 5).
        os.environ["ZMEM_OPENCODE_TRANSCRIPTS"] = os.path.join(
            self.tmp, "not-a-dir")
        rc, out, err = self._run_adapter(transcript_dir="")
        self.assertEqual(rc, 1)
        self.assertIn("no opencode input found", err)
        self.assertNotIn("Traceback", err)

    def test_normalize_v1_message(self):
        record = self._fixture_records()[0]
        turn = mine_mod.normalize_opencode_message(record, "session.jsonl", 0)
        self.assertEqual(turn["session_id"],
                         "00000000-0000-4000-8000-000000000660")
        self.assertEqual(turn["workdir"], "C:/oc-project")
        self.assertEqual(turn["turn_uuid"],
                         "00000000-0000-4000-8000-000000000661")
        self.assertIsNone(turn["parent_uuid"])
        self.assertEqual(turn["seq"], 0)
        self.assertEqual(turn["ts"], "2026-09-10T17:00:00Z")
        self.assertEqual(turn["role"], "user")
        self.assertEqual(
            turn["blocks"],
            [{"type": "text", "text": "remember: store the test command"}])
        self.assertEqual(turn["source_path"], "session.jsonl")
        self.assertEqual(turn["harness"], "opencode")
        # Canonical key ORDER is part of the byte contract.
        self.assertEqual(list(turn.keys()), [
            "session_id", "workdir", "turn_uuid", "parent_uuid", "seq",
            "ts", "role", "blocks", "source_path", "harness"])

    def test_epoch_millisecond_to_utc(self):
        # Fixture record 2's time is the epoch-millisecond case.
        record = self._fixture_records()[1]
        self.assertEqual(record["info"]["time"], 1767225600000)
        turn = mine_mod.normalize_opencode_message(record, "session.jsonl", 1)
        self.assertEqual(turn["ts"], "2026-01-01T00:00:00Z")

    def test_invalid_timestamp_is_null_and_neutral(self):
        records = self._fixture_records()
        turn = mine_mod.normalize_opencode_message(records[2],
                                                   "session.jsonl", 2)
        self.assertEqual(records[2]["info"]["time"], "not-a-time")
        self.assertIsNone(turn["ts"])
        # Neutral in newest ordering: a null ts never outranks a dated turn
        # (it sorts oldest under every None-safe ordering the consumers use).
        dated = mine_mod.normalize_opencode_message(records[3],
                                                    "session.jsonl", 3)
        self.assertEqual(dated["ts"], "2026-09-10T18:00:00Z")
        newest = max((turn, dated), key=lambda t: t["ts"] or "")
        self.assertIs(newest, dated)

    def test_turn_fields_are_deterministic(self):
        # BYTE parity with the committed expected fixtures (the generator in
        # tests/fixtures/opencode/ is the spec; this pins the production
        # port). Covers both raw shapes: fixture {info,parts} and the live
        # SDK records (time.created object + state.output tool parts).
        for src_name, expected_name in (
                ("session.jsonl", "expected-turns.json"),
                ("live-session.jsonl", "expected-live-turns.json")):
            with self.subTest(family=src_name):
                records = self._fixture_records(src_name)
                turns = [mine_mod.normalize_opencode_message(
                    r, src_name, seq) for seq, r in enumerate(records)]
                produced = "".join(
                    json.dumps(t, ensure_ascii=False,
                               separators=(",", ":")) + "\n"
                    for t in turns).encode("utf-8")
                expected = (OPENCODE_FIXTURES / expected_name).read_bytes()
                self.assertEqual(produced, expected)

    def test_adapter_is_read_only_without_queue(self):
        tdir = os.path.join(self.tmp, "ro")
        self._copy_fixture(tdir)
        before = {p.name: p.read_bytes()
                  for p in Path(tdir).iterdir() if p.is_file()}
        candidates = mine_mod._mine_opencode_candidates(tdir)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["type"], "explicit")
        # No writes anywhere in the scratch tree, and no store/queue
        # side-effect: without --queue the opencode lane writes nothing.
        after = {p.name: p.read_bytes()
                 for p in Path(tdir).iterdir() if p.is_file()}
        self.assertEqual(after, before)
        self.assertNotIn("queue", os.listdir(self.tmp))
        self.assertFalse(
            os.path.exists(os.path.join(self.tmp, "store.sqlite")))

    def test_queue_is_idempotent(self):
        tdir = os.path.join(self.tmp, "q")
        transcript = Path(self._copy_fixture(tdir))
        records = [json.loads(line) for line in transcript.read_text(
            encoding="utf-8").splitlines()]
        for record in records:
            record["info"]["worktree"] = str(Path(self.tmp).resolve())
        transcript.write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8")
        rc, out, err = self._run_adapter(transcript_dir=tdir, queue=True)
        self.assertEqual(rc, 0, err)
        queue_dir = Path(self.tmp) / "queue"
        qfiles = list(queue_dir.glob("*.json"))
        self.assertEqual(len(qfiles), 1, qfiles)
        items = json.loads(qfiles[0].read_text(encoding="utf-8"))
        self.assertEqual(len(items), 1)
        # Plan R2 F8 (queue host provenance): the sidecar item is labeled
        # opencode — the hermes fall-through must never claim it.
        self.assertEqual(items[0]["host"], "opencode")
        self.assertEqual(items[0]["source"], "history-mine")
        self.assertIn("dedup_key", items[0])
        # Second queue run is idempotent: dedup_key suppresses the append.
        rc2, out2, err2 = self._run_adapter(transcript_dir=tdir, queue=True)
        self.assertEqual(rc2, 0, err2)
        self.assertIn("already present", err2)
        items2 = json.loads(qfiles[0].read_text(encoding="utf-8"))
        self.assertEqual(len(items2), 1)

    # -- feedback-round hardening (FB-010..013, FB-023) ----------------------

    def test_hostile_lines_are_skipped_never_fatal(self):
        # Review R8/F-008 (FB-010): a hostile line that PARSES as JSON must
        # not crash the miner — the contract is "skipped, never fatal", and
        # a hostile line must not suppress the following good line.
        tdir = os.path.join(self.tmp, "hostile")
        os.makedirs(tdir, exist_ok=True)
        good = self._fixture_records()[0]
        with open(os.path.join(tdir, "h.jsonl"), "w",
                  encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({  # role-less canonical record
                "harness": "opencode", "session_id": "s", "blocks": []})
                + "\n")
            fh.write(json.dumps({  # object-shaped text block
                "info": {"id": "h2", "role": "user",
                         "time": "2026-01-01T00:00:00Z"},
                "parts": [{"type": "text", "text": {"k": 1}}]}) + "\n")
            fh.write(json.dumps({  # Infinity / huge float payloads
                "info": {"id": "h3", "role": "user",
                         "time": "2026-01-01T00:00:00Z"},
                "parts": [{"type": "text",
                           "text": float("inf")}]}) + "\n")
            fh.write("{not json at all\n")  # unparseable
            fh.write(json.dumps(good) + "\n")  # must STILL be harvested
        candidates = mine_mod._mine_opencode_candidates(tdir)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["type"], "explicit")
        self.assertIn("store the test command", candidates[0]["message"])

    def test_u2028_inside_json_strings_is_content(self):
        # Review F-002 (FB-011): splitlines() breaks on U+2028/U+0085/U+2029
        # — legal INSIDE JSON strings — so the old framing split mid-record
        # (the tail fragments parse as garbage and vanish). Newline-only
        # framing keeps the record whole; sanitize collapses the separators
        # in the message, not the framing.
        tdir = os.path.join(self.tmp, "u2028")
        os.makedirs(tdir, exist_ok=True)
        rec = {"info": {"id": "u1", "role": "user",
                        "time": "2026-01-01T00:00:00Z"},
               "parts": [{"type": "text",
                          "text": "remember: alpha\u2028beta\u0085gamma"}]}
        with open(os.path.join(tdir, "u.jsonl"), "w",
                  encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        candidates = mine_mod._mine_opencode_candidates(tdir)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["message"],
                         "remember: alpha beta gamma")

    def test_oversize_file_skipped_whole(self):
        # Review F-003 (FB-012): an oversize file is skipped ENTIRELY (the
        # hermes shape) — the old head-biased byte slice mined the file's
        # oldest turns and silently dropped the newest. The candidate line
        # sits at the file HEAD, so the old slice shape would harvest it;
        # asserting its absence is the discriminating leg. Round-2 review:
        # the file must actually EXCEED the 8 MiB cap (the first draft was
        # ~415 KB and tautological) — precondition asserted.
        tdir = os.path.join(self.tmp, "oversize")
        os.makedirs(tdir, exist_ok=True)
        big_path = os.path.join(tdir, "big.jsonl")
        cap = 8 * 1024 * 1024
        candidate_line = json.dumps(self._fixture_records()[0]) + "\n"
        filler = json.dumps({"info": {"id": "f", "role": "user",
                                      "time": "2026-01-01T00:00:00Z"},
                             "parts": []}) + "\n"
        with open(big_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(candidate_line)
            while fh.tell() <= cap:
                fh.write(filler * 2000)  # ~160KB per write, ~52 writes
        self.assertGreater(os.path.getsize(big_path), cap)  # precondition
        small = os.path.join(tdir, "small.jsonl")
        with open(small, "w", encoding="utf-8", newline="\n") as fill:
            fill.write(json.dumps(self._fixture_records()[0]) + "\n")
        candidates = mine_mod._mine_opencode_candidates(tdir)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["source"],
                         "opencode-session:small.jsonl")

    def test_capture_mode_redaction_applies(self):
        # Review R9 (FB-013): the opencode lane runs the Claude-lane
        # pipeline (sanitize -> redact). In auto mode a secret-bearing
        # candidate is redacted + flagged; manual keeps verbatim + flag.
        tdir = os.path.join(self.tmp, "redact")
        os.makedirs(tdir, exist_ok=True)
        token = "ghp_" + "A1b2C3d4" * 6  # 48 alnum chars -> ghp_ pattern
        rec = {"info": {"id": "r1", "role": "user",
                        "time": "2026-01-01T00:00:00Z"},
               "parts": [{"type": "text",
                          "text": "remember: my token is " + token}]}
        with open(os.path.join(tdir, "r.jsonl"), "w",
                  encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec) + "\n")
        with mock.patch.dict(os.environ,
                             {"ZMEM_CAPTURE_MODE": "auto"}):
            auto = mine_mod._mine_opencode_candidates(tdir)
        self.assertEqual(len(auto), 1)
        self.assertNotIn(token, auto[0]["message"])
        self.assertIn("[REDACTED_SECRET]", auto[0]["message"])
        self.assertTrue(auto[0].get("secret_warning"))
        with mock.patch.dict(os.environ,
                             {"ZMEM_CAPTURE_MODE": "manual"}):
            manual = mine_mod._mine_opencode_candidates(tdir)
        self.assertEqual(len(manual), 1)
        self.assertIn(token, manual[0]["message"])
        self.assertTrue(manual[0].get("secret_warning"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
