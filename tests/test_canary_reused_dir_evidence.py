"""Issue #666 AC1: a compaction on a reused --data-dir is not delivery.

The data dir holds a base ledger of pre-probe rows and a same-session segment
of pre-probe rows. The probe delivers nothing, but a record call that admits
nothing drains the segment, which rewrites the base ledger. The lane must
report hermes-delivery-unverified, with and without that drain.

Runs standalone: python tests/test_canary_reused_dir_evidence.py
"""
import atexit
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CANARY = REPO_ROOT / "scripts" / "host_canary.py"

# Decoy pins BEFORE the guard import: the guard runs at import time.
_TMP = tempfile.mkdtemp(prefix="zmem-canary-666-")
atexit.register(shutil.rmtree, _TMP, True)
os.environ["ZMEM_STORE"] = os.path.join(_TMP, "decoy-store.sqlite")
os.environ["ZMEM_DATA"] = os.path.join(_TMP, "decoy-data")
import _store_guard  # noqa: F401,E402
for _v in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "ZMEM_INJECT",
           "ZMEM_NAMESPACE"):
    os.environ.pop(_v, None)

sys.path.insert(0, str(REPO_ROOT / "skills" / "memory" / "scripts"))
from storelib import delivery_ledger  # noqa: E402

HEAD = "cdf4c76" + "0" * 32


def load_canary():
    spec = importlib.util.spec_from_file_location("host_canary_666", CANARY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def data_dir_for(name):
    path = Path(_TMP) / name
    path.mkdir(parents=True)
    return path


def hermes_root_for(name):
    root = data_dir_for(name + "-hermes-root")
    (root / "hermes").write_bytes(b"#!/bin/sh\n")
    return root


def version_runner(probe):
    """A fake command runner: measurement calls answer, the chat calls
    ``probe(env, cwd, argv)`` and exits 0."""
    def run(argv, *, input_bytes, env, cwd, deadline_s, deadline=None):
        argv = [str(a) for a in argv]
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, b"Hermes 0.21.1\n", b"")
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, HEAD, b"")
        probe(env, cwd, argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    return run


def row(row_id):
    return {"id": row_id, "content": "fixture row %s" % row_id}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ReusedDirCompactionTest(unittest.TestCase):

    def _run(self, name, *, previous_seed, drain):
        mod = load_canary()
        data_dir = data_dir_for(name)
        session = mod.CANARY_SESSION_ID
        if previous_seed:
            # An earlier run of this lane on the same dir: its real seed.
            env = mod._canary_store_env("hermes", REPO_ROOT, data_dir)
            old_id = mod.seed_row(env, REPO_ROOT, mod.CANARY_NS, data_dir)
            self.assertTrue(old_id)
        else:
            old_id = "old-row-base"
        now = time.time()
        delivery_ledger.record(str(data_dir), session, [row(old_id)],
                               "session_start", now=now - 60)
        segment = delivery_ledger._publish_segment(
            str(data_dir), session,
            delivery_ledger._entries_for(
                [row("old-row-segment")], "user_prompt", now - 30, None))
        self.assertIsNotNone(segment)
        base = delivery_ledger.ledger_path(str(data_dir), session)
        seen = {}

        def probe(env, cwd, argv):
            seen["segment_before"] = os.path.exists(segment)
            seen["base_before"] = digest(base)
            if drain:
                seen["admitted"] = delivery_ledger.record_undelivered(
                    str(data_dir), session, [row(old_id)], "user_prompt")
            seen["segment_after"] = os.path.exists(segment)
            seen["base_after"] = digest(base)

        result = mod.run_hermes_lane(
            "hermes-provider-mode", hermes_root_for(name), data_dir,
            "cdf4c76", None, command_runner=version_runner(probe))
        self.assertTrue(seen.get("segment_before"), (seen, result))
        if drain:
            self.assertEqual(seen["admitted"], [], seen)
            self.assertFalse(seen["segment_after"], seen)
            self.assertNotEqual(seen["base_before"], seen["base_after"])
        else:
            self.assertTrue(seen["segment_after"], seen)
            self.assertEqual(seen["base_before"], seen["base_after"])
        return result

    def _assert_unverified(self, result):
        self.assertEqual(result["reason"], "hermes-delivery-unverified",
                         result)
        self.assertEqual(result["verdict"], "fail", result)

    def test_drain_of_old_rows_is_not_delivery(self):
        self._assert_unverified(
            self._run("drain", previous_seed=False, drain=True))

    def test_drain_of_an_earlier_seed_row_is_not_delivery(self):
        self._assert_unverified(
            self._run("drain-seed", previous_seed=True, drain=True))

    def test_no_drain_is_not_delivery(self):
        self._assert_unverified(
            self._run("no-drain", previous_seed=False, drain=False))


if __name__ == "__main__":
    unittest.main()
